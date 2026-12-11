# 成片质检 · Film QC

一个本地运行的成片审核网站。把视频拖进浏览器，检查黑帧、剪辑残帧、音频异常及字幕问题，再按时间码复核。

- 批量导入、最多同时检测 5 条成片、暂停与继续检测、导出 CSV 报告。
- 时间线可跳到问题位置，也可逐帧看截图、确认或排除。
- 可导入 DOCX、TXT、Markdown 剧本，按台词匹配集数，并对照字幕。
- 支持调整字幕同步容差，检查异常字距和繁体字。

## 本机运行

安装 Python 3.11 或 3.12。Windows 可双击 `start.cmd`，首次运行会安装依赖。也可用终端启动：

```sh
python -m pip install -r requirements.txt
python server.py
```

打开 `http://127.0.0.1:8765/`，拖入自己的成片。第一次开启对白识别时需要下载模型，之后音视频处理在运行服务的电脑上完成。

在成片队列切换「单集检测」和「批量检测」。单集模式检测当前预览的成片。批量模式可用 Ctrl 点击逐条选择，用 Shift 点击选择连续区间，也可直接检测待检队列。在「检测设置」可将并发数设为 1 至 5 条，默认 2 条。暂停后，正在运行的任务会在下一个检测检查点停住。

剧本可使用「第12集」标题及「角色名：台词」格式，也支持 Word 的角色、台词两列表格。自动检测结果需要结合原片复核。

## Docker

```sh
docker build -t film-qc .
docker run --name film-qc --restart unless-stopped -p 127.0.0.1:8080:8080 \
  -e QC_USERNAME=reviewer -e QC_PASSWORD -v film-qc-data:/data film-qc
```

启动前在本机或托管平台设置 `QC_PASSWORD`。对外运行时使用 HTTPS 入口，健康检查路径是 `/health`。上传和分析由运行服务的机器完成。当前服务在内存中记录处理进度，保持单实例运行；挂载 `/data` 可保留已导入的剧本。

## 许可证

项目代码采用 MIT 许可证，见 [LICENSE](LICENSE)。FFmpeg、RapidOCR、faster-whisper、OpenCC 及语音识别模型分别使用其上游许可证。
