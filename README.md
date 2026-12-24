# 动态网页图片下载器

基于 Python、PySide6 和 Qt WebEngine 的桌面应用。输入单页 URL 后会先检查网页的 `robots.txt`，再渲染页面、自动滚动发现图片并下载。每个图片 URL 所属网站的 `robots.txt` 也会在下载前检查；规则文件无法读取时会停止访问。重复 URL 和与保存目录中已有图片内容相同的文件会跳过。

## 运行

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

选择保存目录并设置下载上限后，输入 `http://` 或 `https://` 单页地址并点击“开始”。“取消”可中止页面滚动或正在进行的下载。单张图片下载上限为 30 MiB。
