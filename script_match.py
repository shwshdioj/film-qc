from collections import Counter, defaultdict
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
import re
import unicodedata
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

NUMBER = r"[0-9零〇一二两三四五六七八九十百千]+"
EPISODE = re.compile(rf"^(?:[【\[（(]\s*)?(?:(?:第\s*)?({NUMBER})\s*集|(?:EP(?:ISODE)?\.?\s*)({NUMBER}))(?=$|[\s:：.、—–\-】\]）)|·/])",re.I)
ROLE = re.compile(r"^[\w·•]{1,18}(?:\s*[（(][^()（）]{1,22}[）)])?$")
DIRECTION = re.compile(r"^[▲△◆◇※【\[（(]|^\d+[-－—.]\d+|^(?:场景|人物|出场|时间|地点|备注|动作|转场|镜头|字幕|角色|姓名|台词|对白|内景|外景|道具|备注|场次)(?:\s*[:：]|$)")
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DIGITS = dict(zip("零一二三四五六七八九",range(10))) | {"〇":0,"两":2}
UNITS = {"十":10,"百":100,"千":1000}

def normalize(value):
    return re.sub(r"[^\w\u3400-\u9fff]|_", "", unicodedata.normalize("NFKC",value)).lower()

def episode_number(value):
    if value.isdecimal():
        return int(value)
    if all(char in DIGITS for char in value):
        return int("".join(str(DIGITS[char]) for char in value))
    total=0
    digit=None
    for char in value:
        if char in DIGITS:
            digit=DIGITS[char]
        elif char in UNITS:
            total+=(1 if digit is None else digit)*UNITS[char]
            digit=None
        else:
            return 0
    return total+(digit or 0)

def speaker_name(text):
    if ROLE.fullmatch(text) and not DIRECTION.match(text) and not text.isdecimal():
        return re.split(r"[（(]",text,1)[0].strip()
    return ""

def word_text(data):
    try:
        with ZipFile(BytesIO(data)) as archive:
            document=archive.getinfo("word/document.xml")
            if document.file_size>12_000_000:
                raise ValueError("Word 剧本文字量过大")
            xml=archive.read(document)
        if b"<!DOCTYPE" in xml.upper():
            raise ValueError("Word 剧本格式不受支持")
        root=ElementTree.fromstring(xml)
    except (BadZipFile, KeyError, ElementTree.ParseError, RuntimeError) as error:
        raise ValueError("无法读取这个 Word 剧本，请另存为 .docx 后重试") from error

    def paragraphs(container):
        for paragraph in container.iter(WORD+"p"):
            parts=[]
            for item in paragraph.iter():
                if item.tag==WORD+"t":
                    parts.append(item.text or "")
                elif item.tag in {WORD+"br",WORD+"cr",WORD+"tab"}:
                    parts.append("\t" if item.tag==WORD+"tab" else "\n")
            yield "".join(parts)

    body=root.find(WORD+"body")
    if body is None:
        raise ValueError("Word 剧本没有正文")
    lines=[]
    for child in body:
        if child.tag==WORD+"tbl":
            for row in child.findall(WORD+"tr"):
                cells=[" ".join(paragraphs(cell)).strip() for cell in row.findall(WORD+"tc")]
                if len(cells)==2 and speaker_name(cells[0]) and cells[1]:
                    lines.append(cells[0]+"："+cells[1])
                else:
                    lines.extend(cells)
        else:
            lines.extend(paragraphs(child))
    return "\n".join(lines)

def parse_script(name,data):
    suffix=Path(name).suffix.lower()
    if suffix==".docx":
        raw=word_text(data)
    elif suffix in {".txt",".md"}:
        text_encoding="utf-16" if data.startswith((b"\xff\xfe",b"\xfe\xff")) else "utf-8-sig"
        try:
            raw=data.decode(text_encoding)
        except UnicodeError:
            try:
                raw=data.decode("gb18030")
            except UnicodeError as error:
                raise ValueError("剧本编码无法识别，请另存为 UTF-8") from error
        if "\x00" in raw:
            raise ValueError("剧本编码无法识别，请另存为 UTF-8")
    else:
        raise ValueError("剧本支持 DOCX、TXT 或 Markdown")

    episodes={}
    number=None
    pending=""
    for original in raw.splitlines():
        line=unicodedata.normalize("NFKC",original).replace("**","").strip()
        line=re.sub(r"^#{1,6}\s*|^[-•]\s+","",line).strip()
        if not line:
            continue
        heading=EPISODE.match(line)
        if heading:
            number=episode_number(heading[1] or heading[2]) or None
            pending=""
            continue
        if DIRECTION.match(line):
            pending=""
            continue
        fields=re.split(r"\s*[:\t]\s*",line,maxsplit=1)
        if len(fields)==2 and speaker_name(fields[0]):
            role=speaker_name(fields[0])
            spoken=fields[1].strip()
            pending=role if not spoken else ""
        elif pending:
            role, spoken = pending,line
            pending=""
        else:
            continue
        spoken=re.sub(r"^\s*\([^()]*\)\s*","",spoken).strip(" /")
        if len(normalize(spoken))>=2:
            episodes.setdefault(number,[]).append((role,spoken[:600]))
    if not episodes:
        raise ValueError("没有读到角色对白。请使用「角色名：台词」的格式")
    if sum(map(len,episodes.values()))>30_000:
        raise ValueError("剧本对白超过 30000 条，请分卷导入")
    # Unnumbered dialogue is useful for a one-episode script, but never assign it an invented number.
    if any(key is not None for key in episodes):
        episodes.pop(None,None)
    return [{"number":key,"lines":value} for key,value in episodes.items()]

def grams(value):
    return {value[i:i+2] for i in range(len(value)-1)}

def line_similarity(observed, reference):
    if observed==reference:
        return 1.
    ratio=SequenceMatcher(None,observed,reference,autojunk=False).ratio()
    short,long=sorted((observed,reference),key=len)
    if len(short)>=5 and short in long and len(short)>=len(long)*.52:
        ratio=max(ratio,.74+.20*len(short)/len(long))
    return ratio

def evidence_windows(captions,speech,canonicalize):
    windows=[]
    raw=[]
    for label,cues in (("成片字幕",captions),("人声转写",speech)):
        previous=None
        for start,end,text,*rest in cues:
            key=canonicalize(text)
            if 4<=len(key)<=120:
                raw.append((start,end,key))
                windows.append((start,end,text,key,label))
                if previous and -.15<=start-previous[1]<=.85 and len(previous[3]+key)<=120:
                    windows.append((previous[0],end,previous[2]+" "+text,previous[3]+key,label))
                previous=(start,end,text,key)
            else:
                previous=None
    # Use one evidence count per moment even when both OCR and ASR read the line.
    groups=[]
    for start,end,key in sorted(raw):
        if any(start < right-.08 and end > left+.08 and line_similarity(key,other)>=.63
               for left,right,other in groups[-8:]):
            continue
        groups.append((start,end,key))
    return sorted(windows),len(groups)

def align(candidates, number, evidence_count):
    # A monotonic chain prevents a repeated catchphrase from collecting multiple votes.
    best_by_position={}
    for candidate in candidates:
        key=(candidate["line"],round(candidate["time"],1),round(candidate["end"],1))
        prior=best_by_position.get(key)
        if prior is None or candidate["weight"]>prior["weight"]:
            best_by_position[key]=candidate
    selected=sorted(best_by_position.values(),key=lambda row:row["weight"],reverse=True)[:600]
    selected.sort(key=lambda row:(row["time"],row["end"]))
    totals=[]
    previous=[]
    for index,row in enumerate(selected):
        total=row["weight"]
        back=-1
        for earlier in range(index):
            prior=selected[earlier]
            if prior["line"]<row["line"] and prior["end"]<=row["time"]+.18 and totals[earlier]+row["weight"]>total:
                total=totals[earlier]+row["weight"]
                back=earlier
        totals.append(total)
        previous.append(back)
    index=max(range(len(totals)),key=totals.__getitem__)
    strength=totals[index]
    anchors=[]
    while index>=0:
        anchors.append(selected[index])
        index=previous[index]
    anchors.reverse()
    # Use the same evidence total for ranking and the displayed match score.
    score=round(100*strength/(strength+.85+.035*min(evidence_count,20)))
    return {"number":number,"score":score,"strength":strength,"anchors":anchors}

def identify_episode(episodes,captions,speech,canonicalize=normalize):
    windows,evidence_count=evidence_windows(captions,speech,canonicalize)
    result={"state":"insufficient","number":None,"episodes":len(episodes),"candidates":[],"anchors":[]}
    if not windows:
        return result
    by_gram=defaultdict(list)
    lines=[]
    occurrences=defaultdict(set)
    for ep,episode in enumerate(episodes):
        for index,(role,text) in enumerate(episode["lines"]):
            key=canonicalize(text)
            if len(key)<4 or len(key)>600:
                continue
            occurrences[key].add(ep)
            line_id=len(lines)
            lines.append((ep,index,role,text,key))
            for gram in grams(key):
                by_gram[gram].append(line_id)
    options=defaultdict(list)
    for start,end,text,key,source in windows:
        counts=Counter(line for gram in grams(key) for line in by_gram.get(gram,()))
        for line_id,shared in counts.most_common(80):
            ep,index,role,reference,reference_key=lines[line_id]
            if shared<2 or min(len(key),len(reference_key))/max(len(key),len(reference_key))<.48:
                continue
            match=line_similarity(key,reference_key)
            if match < (.77 if min(len(key),len(reference_key))>=6 else .92):
                continue
            distinct=1 if len(occurrences[reference_key])==1 else .68
            options[ep].append({"line":index,"role":role,"reference":reference,"observed":text,"source":source,
                "time":round(float(start),3),"end":round(float(end),3),"match":match,
                "weight":match*min(1.35,.66+min(len(key),len(reference_key))*.055)*distinct*(1 if source=="成片字幕" else .92)})
    ranked=sorted((align(rows,episodes[ep]["number"],evidence_count) for ep,rows in options.items()),
                  key=lambda candidate:(candidate["strength"],len(candidate["anchors"])),reverse=True)
    if not ranked:
        return result
    best=ranked[0]
    result["candidates"]=[{"number":x["number"],"score":x["score"],"count":len(x["anchors"])} for x in ranked[:3]]
    close_runner=len(ranked)>1 and ranked[1]["strength"]>=best["strength"]*.87
    strong=[row for row in best["anchors"] if row["match"]>=.80 and len(normalize(row["reference"]))>=5]
    if close_runner:
        result["state"]="ambiguous"
    elif len(strong)>=2 and best["strength"]>=1.45:
        result["state"]="identified" if best["number"] is not None else "unnumbered"
        result["number"]=best["number"]
    result["score"]=best["score"]
    result["count"]=len(best["anchors"])
    result["anchors"]=[{key:value for key,value in row.items() if key!="weight"} |
                       {"score":round(100*row["match"])} for row in best["anchors"]]
    return result

def script_differences(episode,anchors,captions,canonicalize=normalize):
    lines=[(role,raw,canonicalize(raw)) for role,raw in episode["lines"]]
    for start,end,value,_,_,count,reads,*_ in captions:
        text=canonicalize(value)
        if not 4<=len(text)<=40 or reads<3 or reads*2<=count:
            continue
        overlaps=[a["line"] for a in anchors if min(a["end"],end)-max(a["time"],start)>.18]
        previous=[a["line"] for a in anchors if a["end"]<=start+.18 and start-a["end"]<=12]
        following=[a["line"] for a in anchors if a["time"]>=end-.18 and a["time"]-end<=12]
        if overlaps:
            low,high=min(overlaps),max(overlaps)
        elif previous and following:
            low,high=previous[-1],following[0]
        elif previous:
            low,high=previous[-1],previous[-1]+3
        elif following:
            low,high=following[0]-3,following[0]
        else:
            continue
        nearby=lines[max(0,low):high+1]
        if any(text in line for _,_,line in nearby):
            continue
        candidates={}
        for role,_,line in nearby:
            for index in range(len(line)-len(text)+1):
                reference=line[index:index+len(text)]
                changes=[(old,new) for old,new in zip(text,reference) if old!=new]
                if len(changes)==1:
                    candidates[reference]=(role,changes[0])
        if len(candidates)==1:
            reference,(role,(old,new))=next(iter(candidates.items()))
            yield start,end,role,value,reference,old,new
