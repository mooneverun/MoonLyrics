# MoonLyrics

English · [简体中文](README.zh-CN.md)

Floating desktop lyrics for Apple Music on Windows, with smooth scrolling and liquid glass.

**v0.2.0** · **[Download](https://github.com/mooneverun/MoonLyrics/releases/latest)** · [Release notes](https://github.com/mooneverun/MoonLyrics/releases) · [Report an issue](https://github.com/mooneverun/MoonLyrics/issues)

## Features

- Follows the current song and playback position in Apple Music.
- Choose and order three active lyric sources from Kugou, LRCLIB, NetEase Cloud Music and QQ Music. Unselected sources remain in reserve. No extra login or API key.
- Matches regional track titles across nine Apple Music storefronts (`cn`, `hk`, `tw`, `jp`, `kr`, `us`, `gb`, `sg`, `tr`) and recognizes Chinese, English, Japanese and Korean artist aliases. Chinese lyrics are displayed in Simplified Chinese.
- **Choose lyrics** to review automatic match candidates, search by your own keywords, or import local `.lrc`, `.yrc` and `.krc` files.
- Vertical scrolling, horizontal panning and word-by-word highlighting support 60 or 120 FPS, with slower refresh while idle.
- Adjust lyric font size from 16 to 48 px, choose a font and fine-tune timing. Noto Sans SC Black is bundled. Enhanced LRC, NetEase YRC and Kugou KRC use word-by-word highlighting when timing is available and fall back to line-by-line display otherwise.
- Previous, play/pause and next controls appear on hover, sharing the lyric bar's glass surface.
- Saves matched lyrics locally for repeat playback, with a cache-clearing option.
- Adjustable lyric bar size, with Day, Night or Follow system appearance shared by the lyrics and Settings. Follow system uses the Windows app theme; Settings stop sampling the desktop while hidden.
- Drag the lyric bar or use one of six position shortcuts. MoonLyrics remembers its position on restart and keeps the bar on screen if your monitor layout changes.
- Right-click the lyric bar or launch MoonLyrics again to reopen Settings in the running instance.
- Desktop capture runs and fingerprints frames on a worker thread so unchanged frames can be reused. Windows Magnification is the primary capture backend, with automatic fallback to Windows Graphics Capture (WGC) on supported systems.
- English, 简体中文, 繁體中文, 日本語 and 한국어 interfaces.

## Getting started

1. Download the Windows `.exe` from [Releases](https://github.com/mooneverun/MoonLyrics/releases/latest) and run it. Python is not required.
2. Open Apple Music for Windows and play a song. Lyrics are matched automatically.
3. Choose appearance, source priority or timing in Settings. Language, cache controls and runtime details are under **Status** at the bottom. Drag the lyric bar to move it and hover to use playback controls. Minimizing hides Settings from the taskbar; no tray icon is created. Right-click the lyric bar to open Settings again.

Requires 64-bit Windows 10 (2004+) or Windows 11 and OpenGL 3.3 support. Tested on Windows 11; Windows 10 has not been tested on a physical device. A macOS version is not available yet. The FPS setting is an upper limit, not a guaranteed frame rate.

The single-file EXE caches its extracted runtime by version and payload hash for faster repeat launches. It tries AppData first, then the system temporary folder, then `MoonLyrics-data\runtime\` beside the EXE. It automatically clears unused runtimes from previous builds. Only the EXE needs to be copied to another computer.

## Notes

- Initial lyric searches require an internet connection; cached matches can be read locally. Coverage and timing depend on third-party sources. MoonLyrics does not use Apple Music's subscription lyrics.
- Desktop images are processed locally and are never saved or uploaded. Lyric searches send song metadata to catalog and lyric services.
- Settings and rotating logs are stored in `%LOCALAPPDATA%\MoonLyrics\`. Rapid settings changes are saved together with an atomic file replacement. The `cache\lyrics\` subfolder has automatic expiry and cleanup.
- If that data folder is not writable, a `MoonLyrics-data` folder beside the EXE stores the portable profile. Later launches continue using that profile.

<details>
<summary>Run from source or build an EXE</summary>

With Python 3.12, run these commands in the project directory:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe main.py
.\build.ps1 -Python .\.venv\Scripts\python.exe
```

Output: `dist\MoonLyrics.exe`. The application version is recorded in [VERSION](VERSION).
For a portable folder that requires no temporary extraction at startup, add `-Portable` to the build command. Output: `dist\MoonLyrics\`.

Use `-WorkRoot "$env:TEMP\moonlyrics-release"` to put both `build\` and `dist\` outside the project.

The lyric finder currently sends `MoonLyrics/0.1` in its HTTP User-Agent. It can use `MoonLyrics/{__version__}` to track the application version. Check any request-header tests before changing it. [Lyric finder source](moonlyrics/lyrics/finder.py)

</details>

## License

[GNU GPL v3.0](LICENSE). The bundled font has its own [SIL Open Font License](assets/NotoSansSC-OFL.txt).

Settings icons: [Lucide / ISC](assets/Lucide-LICENSE.txt).

The liquid glass renderer adapts [Glasswork](https://github.com/kubai087/glasswork) (`4f0b6744`, [MIT](assets/Glasswork-LICENSE.txt)), with neutral transmission and the continuous end profile from [Atrium](https://github.com/wynter-yaxley/atrium-desktop) (`2e51d036`, [MIT](assets/Atrium-LICENSE.txt)).
