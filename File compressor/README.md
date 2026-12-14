# Compressor

Minimalist Windows desktop file compressor built with Python and PyQt6.

## Compression Modes

- **Best Compression**: Automatic optimal size reduction across three profiles (*Balanced*, *Maximum compression*, *High quality*). Never outputs a file larger than the input.
- **Target Size**: Dedicated byte/KB/MB/GB ceiling (*Per file* or *Total batch*) achieved via binary quality/scale search, 2-pass bitrate control, and embedded media budgeting.
- **Target Percentage**: Compress each file to an exact percentage of its original size (e.g. `50%`).

## Supported Formats

| Category | Extensions |
| :--- | :--- |
| **Video** | `.mp4`, `.mkv`, `.mov`, `.avi`, `.webm`, `.wmv`, `.flv`, `.m4v` |
| **Audio** | `.mp3`, `.wav`, `.flac`, `.m4a`, `.aac`, `.ogg`, `.wma` |
| **Images** | `.jpg`, `.jpeg`, `.png`, `.webp`, `.gif` (static & animated), `.bmp`, `.tiff`, `.tif` |
| **Documents** | `.pdf`, `.pptx`, `.docx`, `.xlsx` |
| **Archives & Data** | `.zip`, `.json`, `.svg`, `.html`, `.xml`, `.csv`, `.txt`, `.md` (plus arbitrary files via `.zip` archiving) |

## Quick Start

```powershell
cd "File compressor"
pip install -r requirements.txt
python app.py
```

Or double-click `Run_Compressor.bat`.
