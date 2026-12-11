from difflib import SequenceMatcher
from pathlib import Path
import os, re, subprocess, sys, wave

import numpy as np

from script_match import identify_episode, normalize, script_differences

WORK = Path(__file__).resolve().parents[2] / "work"
CREATE = getattr(subprocess, "CREATE_NO_WINDOW", 0)

def dependency(folder):
    path = WORK / folder
    if path.is_dir() and str(path) not in sys.path:
        sys.path.insert(0, str(path))

def ffmpeg(*args):
    dependency("pylib")
    import imageio_ffmpeg
    return [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", *map(str, args)]

def run(*args):
    result = subprocess.run(ffmpeg(*args), capture_output=True, creationflags=CREATE)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-900:])
    return result.stdout, result.stderr.decode("utf-8", "replace")

CJK = r"[㐀-鿿]"

def similarity(left, right):
    return SequenceMatcher(None, left, right, autojunk=False).ratio()

def simplified_converter():
    dependency("textlib")
    from opencc import OpenCC
    return OpenCC("t2s.json").convert

def measured_spacing(box, frame, text):
    characters="".join(text.split())
    if not re.fullmatch(CJK + "{2,40}",characters):
        return None
    box = np.asarray(box)
    x0,y0 = np.floor(box.min(axis=0)).astype(int)
    x1,y1 = np.ceil(box.max(axis=0)).astype(int)
    crop = frame[max(y0,0):y1, max(x0,0):x1]
    if crop.size < 100:
        return None
    brightness=crop.min(axis=2)
    boundaries=[]
    for threshold in (210,225,235):
        occupied=(brightness>=threshold).sum(axis=0)>=max(1,round(crop.shape[0]*.06))
        runs=np.flatnonzero(np.diff(np.r_[False,occupied,False])).reshape(-1,2)
        if len(runs)<len(characters):
            continue
        gaps=runs[1:,0]-runs[:-1,1]
        splits=np.sort(np.argsort(gaps)[-(len(characters)-1):])
        widths=runs[np.r_[splits,len(runs)-1],1]-runs[np.r_[0,splits+1],0]
        typical=float(np.median(widths))
        if typical<6 or np.any(widths<typical*.56) or np.any(widths>typical*1.42):
            continue
        gaps=gaps[splits]
        widest=int(np.argmax(gaps))
        other=np.delete(gaps,widest)
        minimum=typical*.62 if not len(other) else max(typical*.55,float(np.median(other))+typical*.24)
        if gaps[widest]>=max(5,minimum):
            boundaries.append((widest+1,float(gaps[widest])/typical))
    for index, _ in boundaries:
        matching=[ratio for position,ratio in boundaries if index==position]
        if len(matching)>=2:
            return characters,index,float(np.median(matching))
    return None

def collect_spacing(votes, gaps):
    unique={(characters,index):ratio for characters,index,ratio in gaps}
    for key,ratio in unique.items():
        count,total=votes.get(key,(0,0.))
        votes[key]=(count+1,total+ratio)

def confirmed_spacing(votes, count):
    matches=[(votes_count,total/votes_count,text,index) for (text,index),(votes_count,total) in votes.items()
             if votes_count>=2 and votes_count*2>=count]
    if not matches:
        return None
    _,ratio,text,index=max(matches)
    return text,index,ratio

def recognize(path, fps, duration, folder, progress, band, timestamps=None, *, checkpoint=lambda: None):
    dependency("ocrlib")
    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1, use_angle_cls=False)
    step = max(1, round(fps / 4))
    top, bottom = band
    width = 480
    height = round((bottom-top)*640)
    filters = f"select=not(mod(n\\,{step})),scale={width}:640,crop={width}:{height}:0:{round(top*640)},format=bgr24"
    command = ffmpeg("-loglevel", "error", "-i", path, "-an", "-vf",filters,
                    "-fps_mode","passthrough","-pix_fmt","bgr24","-f","rawvideo","-")
    captions = []
    with (folder/"ocr.log").open("wb") as log, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, creationflags=CREATE) as process:
        count = 0
        while data := process.stdout.read(width*height*3):
            if len(data) != width*height*3:
                break
            checkpoint()
            moment = float(timestamps[count*step]) if timestamps is not None and count*step<len(timestamps) else count * step / fps
            count += 1
            frame = np.frombuffer(data, np.uint8).reshape(height,width,3)
            result, _ = engine(frame, use_cls=False)
            lines = []
            edge = False
            for rect, value, confidence in result or []:
                if float(confidence) < .65 or not re.search(CJK,value):
                    continue
                rect = np.asarray(rect)
                if np.ptp(rect[:,1]) < 9:
                    continue
                edge |= bool(rect[:,0].min() < 7 or rect[:,0].max() > width-7 or
                             (bottom > .98 and rect[:,1].max() > height-7))
                lines.append((rect, value, float(confidence)))
            rows = []
            for rect, value, score in sorted(lines, key=lambda line: line[0][:,1].mean()):
                center = rect[:,1].mean()
                if not rows or abs(center-rows[-1][0]) > max(7,np.ptp(rect[:,1])*.48):
                    rows.append((center,[]))
                rows[-1][1].append((rect, value, score))
            ordered = []
            gaps = []
            for _, row in rows:
                row.sort(key=lambda line: line[0][:,0].min())
                line_text=" ".join(value for _,value,_ in row)
                ordered.append(line_text)
                gap=measured_spacing(np.concatenate([rect for rect,_,_ in row]),frame,line_text)
                if gap:
                    gaps.append(gap)
            value = "\n".join(ordered)
            interval = step / fps
            confidence = sum(score for _,_,score in lines)/len(lines) if lines else 0
            canonical = normalize(value)
            prior = normalize(captions[-1][2]) if captions else ""
            same = canonical==prior or min(len(canonical),len(prior))>=5 and similarity(canonical,prior)>=.78
            limit = interval*1.22 if canonical==prior else interval*.65
            if value and captions and same and moment - captions[-1][1] < limit:
                previous=captions[-1]
                previous[1] = min(duration,moment+interval)
                previous[3] += int(edge)
                collect_spacing(previous[4], gaps)
                previous[5] += 1
                previous[8][canonical] = previous[8].get(canonical,0)+1
                if confidence >= .80:
                    previous[7][canonical] = previous[7].get(canonical,0)+1
                if confidence > previous[6]:
                    previous[2]=value
                    previous[6]=confidence
            elif value:
                votes = {canonical:1} if confidence >= .80 else {}
                spacing_votes={}
                collect_spacing(spacing_votes,gaps)
                captions.append([moment,min(duration,moment+interval),value,int(edge),spacing_votes,1,confidence,votes,{canonical:1}])
            if count % 8 == 0:
                progress(28+round(46*min(1,moment/duration)), "正在识别成片字幕")
        if process.wait():
            raise RuntimeError("字幕画面解码失败")
    return [cue[:4]+[confirmed_spacing(cue[4],cue[5]),cue[5],cue[7].get(normalize(cue[2]),0),cue[8].get(normalize(cue[2]),0)]
            for cue in captions if cue[5]>1]

def transcribe(path, folder, *, checkpoint=lambda: None):
    dependency("asrlib")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    from faster_whisper import WhisperModel
    wav = folder / "speech.wav"
    run("-loglevel","error","-y","-i",path,"-vn","-ac","1","-ar","16000",wav)
    with wave.open(str(wav),"rb") as audio:
        samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype("float32")/32768
    cache = WORK/"models" if WORK.is_dir() else Path(__file__).parent/"models"
    model = WhisperModel("base",device="cpu", compute_type="int8", cpu_threads=2, download_root=str(cache))
    checkpoint()
    segments,_ = model.transcribe(samples,language="zh",beam_size=5,word_timestamps=True)
    speech=[]
    for segment in segments:
        checkpoint()
        text=segment.text.strip()
        if text:
            speech.append((segment.start,segment.end,text))
    return speech

AUDIO = dict(
    rate=48000,
    window=.05,            # 电平统计窗口，秒
    silence_db=-50,        # 低于此电平视为静音
    silence_min=1.0,       # 节目中段静音超过此时长才提示，秒
    edge_silence_min=3.0,  # 片头片尾静音超过此时长才提示，秒
    dropout_db=-60,        # 断档：骤降到此电平以下
    dropout_context_db=-35,# 断档前后都高于此电平
    clip_level=.995,       # 采样绝对值超过此值视为过载
    clip_samples=4,        # 单个窗口内过载采样达到此数才算削波
    loudness_target=-16.0, # 目标综合响度 LUFS
    loudness_range=2.0,    # 允许偏差 LU
    true_peak_max=-1.0,    # 真峰值上限 dBTP
)

READING = dict(
    min_duration=.8,          # 单条字幕最短停留，秒（OCR 每秒采样 4 次，测量误差约 0.25 秒）
    max_cps=8.0,              # 每秒最多字数
    line_max_portrait=16,     # 竖屏单行最多字数
    line_max_landscape=22,    # 横屏单行最多字数
)

def audio_layout(log):
    match = re.search(r"Stream #\d+:\d+[^\n]*?: Audio: [^\n]*?(\d+) Hz, ([^,\n]+)", log)
    return (int(match[1]), match[2].strip()) if match else None

def summary_value(log, label, unit):
    found = re.findall(label + r":\s+(-?[\d.]+|-inf)\s+" + unit, log)
    if not found or found[-1] == "-inf":
        return None
    return float(found[-1])

def analyze_audio(path, layout, duration, folder):
    """Returns ([(kind,start,end,title,detail)], summary)."""
    if layout is None:
        return [("无音轨",0,None,"成片没有音轨","未检测到音频流，确认是否漏混音或导出时关闭了音频")], {"present":False}
    rules = AUDIO
    rate = rules["rate"]
    channels = 1 if re.match(r"(mono|1 channels?)$", layout[1]) else 2
    window = round(rate*rules["window"])
    command = ffmpeg("-i", path, "-vn", "-map", "0:a:0", "-af", "ebur128=peak=true",
                     "-ac", channels, "-ar", rate, "-f", "f32le", "-")
    levels, peaks, clip_windows = [], [], []
    energy = np.zeros(channels)
    cross = 0.
    total = 0
    log_path = folder/"audio.log"
    with log_path.open("wb") as log, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, creationflags=CREATE) as process:
        block = window*20*channels*4
        while data := process.stdout.read(block):
            samples = np.frombuffer(data[:len(data)//(4*channels)*4*channels], np.float32).reshape(-1, channels)
            if not len(samples):
                break
            start_window = len(levels)
            count = -(-len(samples)//window)
            padded = np.zeros((count*window, channels), np.float32)
            padded[:len(samples)] = samples
            frames = padded.reshape(count, window, channels)
            # 按各声道自身能量取电平，取较响的声道。不先混成单声道，
            # 否则左右反相时会互相抵消，被误判成无声。
            power = (frames.astype(np.float64)**2).mean(axis=1)
            levels.extend(10*np.log10(power.max(axis=1)+1e-12))
            peaks.extend(np.abs(frames).max(axis=(1,2)))
            hot = (np.abs(frames) >= rules["clip_level"]).sum(axis=(1,2))
            clip_windows.extend((start_window+i, int(hot[i])) for i in np.flatnonzero(hot >= rules["clip_samples"]))
            energy += (samples.astype(np.float64)**2).sum(axis=0)
            if channels == 2:
                cross += float((samples[:,0].astype(np.float64)*samples[:,1]).sum())
            total += len(samples)
        if process.wait():
            raise RuntimeError("音频解码失败")
    log_text = log_path.read_text("utf-8", "replace")
    levels = np.asarray(levels)
    step = rules["window"]
    found = []
    summary = {"present":True, "layout":layout[1], "sampleRate":layout[0],
               "loudness":summary_value(log_text,"I","LUFS"), "range":summary_value(log_text,"LRA","LU"),
               "truePeak":summary_value(log_text.split("True peak:")[-1] if "True peak:" in log_text else "","Peak","dBFS")}
    if not total:
        return [("无音轨",0,None,"音轨为空","音频流没有可解码的采样")], summary
    if levels.max() < rules["dropout_db"]:
        found.append(("音频静音",0,duration,"音轨全程无声",f"整条音轨最高电平 {levels.max():.0f} dBFS"))
        return found, summary

    def runs(mask):
        return np.flatnonzero(np.diff(np.r_[False,mask,False])).reshape(-1,2)

    for a,b in runs(levels < rules["silence_db"]):
        length = (b-a)*step
        at_edge = a == 0 or b >= len(levels)-1
        if length >= (rules["edge_silence_min"] if at_edge else rules["silence_min"]):
            where = "片头" if a == 0 else "片尾" if at_edge else ""
            found.append(("音频静音",a*step,min(duration,b*step),f"{where}音频静音 {length:.1f} 秒",
                          f"电平持续低于 {rules['silence_db']} dBFS，确认是否漏了对白、音乐或环境声"))
    loud = levels > rules["dropout_context_db"]
    for a,b in runs(levels < rules["dropout_db"]):
        if 2 <= b-a < round(rules["silence_min"]/step) and a > 0 and b < len(levels) and loud[a-1] and loud[b]:
            found.append(("音频断档",a*step,b*step,"疑似音频断档",
                          f"声音从 {levels[a-1]:.0f} dBFS 骤降到无声 {(b-a)*step:.2f} 秒后恢复，常见于剪辑缝隙或缺少环境声"))
    events = []
    for index, count in clip_windows:
        if events and index-events[-1][1] <= round(.5/step):
            events[-1][1] = index
            events[-1][2] += count
        else:
            events.append([index, index, count])
    for a,b,count in events[:30]:
        found.append(("音频削波",a*step,(b+1)*step,"音频疑似过载削波",
                      f"约 {count} 个采样达到满刻度，回听是否有破音"))
    if len(events) > 30:
        found.append(("音频削波",events[30][0]*step,None,f"另有 {len(events)-30} 处疑似削波未逐条列出","整体音量可能过高，建议检查母带限幅"))
    if channels == 2:
        rms = 10*np.log10(energy/total+1e-12)
        quiet, active = int(np.argmin(rms)), int(np.argmax(rms))
        if rms[quiet] < -60 and rms[active] > -40:
            side = "左" if quiet == 0 else "右"
            found.append(("声道异常",0,None,f"{side}声道几乎无声",
                          f"左 {rms[0]:.0f} dBFS · 右 {rms[1]:.0f} dBFS，手机外放或耳机会只有一边有声"))
        # 相关性只在两个声道都有声时才有意义；单边无声已在上面单独提示。
        if rms.min() >= -60:
            correlation = cross/np.sqrt(energy[0]*energy[1]+1e-12)
            summary["correlation"] = round(float(correlation),3)
            if correlation < -.3:
                # (L+R)/2 的能量相对两声道平均能量：同相 0 dB，不相关 -3 dB，完全反相趋近 -∞
                ratio = max(energy.sum()+2*cross,0.)/(2*energy.sum())
                loss = 10*np.log10(ratio+1e-12)
                strength = "完全反相" if correlation <= -.95 else "疑似反相"
                mixed = "混成单声道几乎完全抵消" if -loss >= 40 else f"混成单声道约损失 {-loss:.0f} dB"
                found.append(("声道异常",0,None,f"左右声道{strength}",
                              f"声道相关性 {correlation:.2f}，{mixed}；"
                              "手机外放、部分平台转码会按单声道播放，人声可能几乎听不到"))
    loudness = summary["loudness"]
    if loudness is not None and abs(loudness-rules["loudness_target"]) > rules["loudness_range"]:
        direction = "偏低" if loudness < rules["loudness_target"] else "偏高"
        found.append(("响度",0,None,f"整体响度{direction}：{loudness:.1f} LUFS",
                      f"目标 {rules['loudness_target']:.0f} ±{rules['loudness_range']:.0f} LUFS，集与集之间响度不一致会让观众频繁调音量"))
    peak = summary["truePeak"]
    if peak is not None and peak > rules["true_peak_max"]:
        loudest = int(np.argmax(peaks))
        found.append(("响度",loudest*step,(loudest+1)*step,f"真峰值过高：{peak:.1f} dBTP",
                      f"上限 {rules['true_peak_max']:.0f} dBTP，平台转码后容易破音；此处为全片最大峰值位置"))
    return found, summary

def insert_candidates(area, changes, pts, black):
    def pattern_distance(i,j):
        difference=area[i].astype(np.float32)-area[j]
        return float(np.abs(difference-difference.mean()).mean())

    cuts=np.flatnonzero(changes>=23)+1
    for a,b in zip(cuts,cuts[1:]):
        if not (a>=5 and b+4<len(area) and 1<=b-a<=2 and pts[b]-pts[a]<=.09):
            continue
        if black[a-1:b+1].any():
            continue
        # Strong changes on consecutive frames are common during fast camera motion.
        entering,leaving=changes[a-1],changes[b-1]
        boundary=min(entering,leaving)
        surroundings=max(float(changes[a-5:a-1].max()),float(changes[b:b+4].max()))
        if surroundings>min(13,boundary*.40):
            continue
        structure=min(pattern_distance(a-1,a),pattern_distance(b-1,b))
        if structure<max(17,boundary*.56):
            continue
        returns_to_shot=pattern_distance(a-1,b)<=min(12,structure*.40)
        if b-a==1 and boundary>=31 or returns_to_shot:
            yield int(a),int(b),returns_to_shot

def analyze(path, folder, script, subtitles, band, progress, *, speech_review=False, checkpoint=lambda: None):
    progress(4,"正在逐帧解码")
    frames_raw, log = run("-i",path,"-map","0:v:0","-an","-vf",
                          "scale=96:170,format=gray,showinfo","-fps_mode","passthrough","-f","rawvideo","-")
    frames = np.frombuffer(frames_raw,np.uint8).reshape(-1,170,96)
    info = re.search(r"Video:.*?,\s*(\d+)x(\d+).*?,\s*([\d.]+) fps", log)
    pts = np.array([float(t) for t in re.findall(r"\bn:\s*\d+.*?pts_time:([\d.e+-]+)",log)])
    if len(pts)!=len(frames) or not len(frames):
        raise RuntimeError("无法读取完整视频帧")
    pts -= pts[0]
    tick = float(np.median(np.diff(pts))) if len(pts)>1 else 1/30
    fps = float(info[3]) if info else 1/tick
    duration = float(pts[-1])+tick
    issues, notes = [], []
    def add(kind, start, title, detail, *, end=None, frame=None, sync=None):
        index = min(len(pts)-1,int(np.searchsorted(pts,max(0,start)-.00002))) if frame is None else frame
        item=dict(type=kind, time=round(float(start),3), end=round(float(end),3) if end is not None else None,
                           title=title, detail=detail, frame=int(index), frames=[round(float(pts[i]),6) for i in
                           range(max(0,index-1),min(len(pts),index+2))])
        if sync is not None:
            item["sync"]=sync
        issues.append(item)

    def add_sync(caption_start,caption_end,speech_start,speech_end,title,detail,*,start_only=False):
        start_offset=round(float(caption_start-speech_start),3)
        end_offset=None if start_only else round(float(caption_end-speech_end),3)
        error=max(abs(start_offset),abs(end_offset or 0))
        if error>.20:
            add("字幕同步",min(caption_start,speech_start),title,detail,end=max(caption_end,speech_end),
                sync={"error":error,"start":start_offset,"end":end_offset})
    def runs(mask):
        return np.flatnonzero(np.diff(np.r_[False,mask,False])).reshape(-1,2)
    black = (frames <= 15).mean(axis=(1,2)) >= .985
    for a,b in runs(black):
        add("黑帧",pts[a],"近全黑画面",f"连续 {b-a} 帧",end=pts[b] if b<len(pts) else duration,frame=int(a))
    white = (frames >= 225).mean(axis=(1,2)) >= .985
    for a,b in runs(white):
        add("白帧",pts[a],"近全白画面",f"连续 {b-a} 帧",end=pts[b] if b<len(pts) else duration,frame=int(a))
    blank = black | white
    # Leave the subtitle band out of the visual cut comparison.
    area = np.concatenate((frames[:,6:round(170*band[0]),:],frames[:,round(170*band[1]):,:]),axis=1)
    changes=[]
    for i in range(1,len(area),1200):
        batch=area[i-1:i+1200].astype(np.int16)
        changes.extend(np.abs(np.diff(batch,axis=0)).mean(axis=(1,2)))
    changes=np.asarray(changes)
    inserted=set()
    for a,b,returns_to_shot in insert_candidates(area,changes,pts,blank):
        context="两侧画面相近" if returns_to_shot else "两侧镜头稳定"
        add("剪辑残帧",pts[a],"疑似剪辑残帧",f"{context}，中间插入 {b-a} 帧不同画面",end=pts[b],frame=a)
        inserted.update(range(a,b))
    # 闪帧：1–2 帧亮度突变，前后画面亮度一致。
    luma=frames.mean(axis=(1,2))
    for width in (1,2):
        for a in range(1,len(luma)-width):
            b=a+width
            if blank[a:b].any() or inserted.intersection(range(a,b)) or abs(luma[a-1]-luma[b])>12:
                continue
            jumps=luma[a:b]-(luma[a-1]+luma[b])/2
            if np.all(np.abs(jumps)>=60) and (np.all(jumps>0) or np.all(jumps<0)):
                inserted.update(range(a,b))
                kind="变亮" if jumps[0]>0 else "变暗"
                add("闪帧",pts[a],f"疑似闪帧（{kind}）",
                    f"{width} 帧亮度突变：{luma[a-1]:.0f} → {luma[a]:.0f} → {luma[b]:.0f}，前后画面亮度一致",end=pts[b],frame=a)
    for a,b in runs(changes<.12):
        if pts[b]-pts[a]>=.22 and not black[a:b+1].all():
            add("停帧",pts[a],"画面疑似停住",f"近乎相同画面持续 {pts[b]-pts[a]:.2f} 秒",end=pts[b],frame=int(a))
    progress(24,"正在检查音频")
    audio={"present":None}
    try:
        found,audio=analyze_audio(path,audio_layout(log),duration,folder)
        for kind,start,end,title,detail in found:
            add(kind,start,title,detail,end=end)
    except Exception as e:
        print("Audio:",repr(e),flush=True)
        notes.append("本次音频检查失败，其他已完成的检查仍可查看。")
    progress(27,"画面和音频扫描完成")
    captions, speech = [], []
    if subtitles:
        try:
            captions = recognize(path,fps,duration,folder,progress,band,pts,checkpoint=checkpoint)
            if not captions:
                notes.append("字幕识别区域没有读到稳定字幕，可调整字幕区域后再试。")
        except Exception as e:
            print("OCR:",repr(e),flush=True)
            notes.append("本次字幕画面识别失败，其他已完成的检查仍可查看。")
        for a,b,value,edge,spacing,*_ in captions:
            if edge >= 2:
                add("字幕裁切",a,"字幕疑似贴边或裁切",value,end=b)
            if spacing:
                text,index,ratio=spacing
                add("字幕空格",a,"字幕有明显字距空档",
                    f"{text[:index]}　{text[index:]} · 「{text[index-1]}」和「{text[index]}」之间约 {ratio:.0%} 个字宽",end=b)
        portrait = bool(info) and int(info[1]) < int(info[2])
        rules = dict(READING, line_max=READING["line_max_portrait" if portrait else "line_max_landscape"])
        sample = max(1, round(fps/4))/fps   # OCR 采样间隔，时长测量误差约一个间隔
        for a,b,value,*_ in captions:
            characters = len(normalize(value))
            if characters < 2:
                continue
            shown = b-a
            if shown < rules["min_duration"] and characters >= 3:
                add("字幕可读性",a,f"字幕停留过短（约 {shown:.2f} 秒）",
                    f"「{value}」{characters} 字，建议至少 {rules['min_duration']:.1f} 秒，观众可能来不及读完",end=b)
            elif characters >= 6 and characters/(shown+sample) > rules["max_cps"]:
                add("字幕可读性",a,f"字幕读速过快（约 {characters/shown:.1f} 字/秒）",
                    f"「{value}」{characters} 字显示约 {shown:.2f} 秒，建议不超过 {rules['max_cps']:.0f} 字/秒",end=b)
            longest = max(value.split("\n"), key=lambda line: len(normalize(line)))
            if len(normalize(longest)) > rules["line_max"]:
                add("字幕可读性",a,f"单行字幕过长（{len(normalize(longest))} 字）",
                    f"「{longest}」 · {'竖屏' if portrait else '横屏'}建议单行不超过 {rules['line_max']} 字",end=b)
        for i,(a,b,value,*_) in enumerate(captions):
            first = normalize(value)
            following = []
            for aa,bb,other,*_ in captions[i+1:i+4]:
                if aa-b>3 or following and aa-following[-1][1]>1.5:
                    break
                fragment=normalize(other)
                if not fragment:
                    break
                following.append((aa,bb,fragment))
                combined="".join(x[2] for x in following)
                if (len(following)>=2 and len(first)>=5 and first.startswith(following[0][2])
                        and similarity(first,combined)>=.77):
                    add("字幕重复",a,"同一句字幕先整句出现，随后再次分段出现",value,end=following[-1][1])
                    break
                if len(combined)>len(first)+2:
                    break
    if subtitles or script:
        progress(78,"正在转写实际对白")
        try:
            speech = transcribe(path,folder,checkpoint=checkpoint)
        except Exception as e:
            print("ASR:",repr(e),flush=True)
            notes.append("本次对白转写失败，无法核对对白与字幕。")
    if subtitles:
        visible = captions
        for a,b,value in speech:
            heard = normalize(value)
            if len(heard)<3 or not visible:
                continue
            nearby = [(x,y,z) for x,y,z,*_ in visible if x<=b+.35 and y>=a-.35]
            if not nearby and len(heard)>=5:
                add("字幕漏句",a,"检测到对白，附近未读到字幕",value,end=b)
                continue
            matches=[(similarity(heard,normalize(z)),x,y,z) for x,y,z in nearby]
            if not matches:
                continue
            matches.sort(key=lambda p:(p[0],max(0,min(p[2],b)-max(p[1],a))),reverse=True)
            score,x,y,z=matches[0]
            if (speech_review and .7<=score<1 and len(heard)>=4 and len(heard)==len(normalize(z))
                    and min(b,y)-max(a,x)>=.35):
                add("对白文字待核",max(a,x),"字幕与语音转写有差异",f"字幕「{z}」 · 转写「{value}」",end=min(duration,max(b,y)))
            if score>=.86:
                detail=f"字幕 {x:.2f}–{y:.2f} 秒 · 人声约 {a:.2f}–{b:.2f} 秒"
                add_sync(x,y,a,b,"字幕与人声时间疑似不一致",detail)
        for a,b,value,*_ in captions:
            if len(normalize(value))<5 or not speech:
                continue
            nearby=[(x,y,z) for x,y,z in speech if x<b+3 and y>a-1]
            overlapping=[v for v in nearby if v[0]<b+.1 and v[1]>a+.1]
            for i,(x,y,z) in enumerate(nearby):
                combined=normalize(z)
                if i+1<len(nearby) and nearby[i+1][0]-y<1.1:
                    combined+=normalize(nearby[i+1][2])
                if x-b>.12 and x-a>=.40 and similarity(normalize(value),combined)>=.62 and not any(
                    similarity(normalize(value),normalize(line))>=.45 for _,_,line in overlapping):
                    add_sync(a,b,x,y,"字幕疑似早于对应对白",f"画面「{value}」 · 对应人声约 {x:.2f} 秒开始",start_only=True)
                    break
    episode = None
    simplify=lambda text:text
    if captions or script:
        try:
            simplify=simplified_converter()
        except (ImportError,OSError,RuntimeError) as error:
            print("OpenCC:",repr(error),flush=True)
            notes.append("本次无法检查繁体字。请通过启动脚本补齐依赖。")
        for a,b,value,_,_,count,_,observed_reads in captions:
            converted=simplify(value)
            if observed_reads>=3 and observed_reads*2>count and converted!=value:
                add("字幕繁体字",a,"成片字幕含繁体或异体字",f"成片「{value}」 · 简体建议「{converted}」",end=b)

    def canonicalize(value):
        return normalize(simplify(value))

    if script:
        progress(94,"正在比对各集剧本台词")
        episode=identify_episode(script,captions,speech,canonicalize)
        if episode["state"]=="identified":
            reference_episode=next(item for item in script if item["number"]==episode["number"])
            for a,b,role,value,reference,old,new in script_differences(reference_episode,episode["anchors"],captions,canonicalize):
                heard=[canonicalize(text) for x,y,text in speech if min(y,b)-max(x,a)>=.25]
                if any(canonicalize(value) in text and reference not in text for text in heard):
                    continue
                add("字幕疑似错字",a,f"「{old}」疑似应为「{new}」",
                    f"第 {episode['number']} 集 · {role} · 剧本「{reference}」 · 成片「{value}」",end=b)
    for i,item in enumerate(sorted(issues,key=lambda v:v["time"])):
        item["id"]=str(i+1)
    issues.sort(key=lambda v:float(v["time"]))
    return dict(issues=issues,notes=notes,fps=round(fps,2),duration=round(duration,3),
                frameCount=len(pts),size=f"{info[1]} × {info[2]}" if info else "", captions=len(captions), speech=len(speech), episode=episode,
                audio=audio)
