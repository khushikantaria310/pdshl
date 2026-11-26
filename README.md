![CI](https://github.com/khushikantaria310/pdshl/actions/workflows/ci.yml/badge.svg)

 pdshl

A terminal-native PDF reader for kitty-protocol terminals. Renders real
page images directly inside your terminal pane, fully keyboard-driven —
no separate app, no floating window.

Why does this exist?

Honestly? Mostly for fun, and to actually learn something real. Your file
manager already opens PDFs just fine — this is `icat` that got a little
ambitious. Building it taught me a lot about concurrency and terminal
protocols along the way.

 Features

* Renders real PDF pages as images directly in the terminal
* Full-text search across the whole document, with matches highlighted
* Background prerendering so page turns feel close to instant
* Hot reload — detects and reloads automatically if the PDF changes on disk
* Zoom and color inversion for dark-mode reading
* Fit-page, fit-width, and actual-size views with scrollable pages
* Animated gallery-swipe page transitions
* Saves highlights into a new, separate copy of the file — never touches the original
* File picker — browse and select a PDF from a folder, file-manager style
* Table of contents navigation for PDFs with a built-in outline


 Installation

#### Option 1: Standalone Binary (No Python required)
Download the self-contained executable and run it directly:
```bash
chmod +x pdshl
./pdshl path/to/file.pdf
```

#### Option 2: Install via pipx
1. Clone the repo:

```fish
git clone https://github.com/khushikantaria310/pdshl.git
cd pdshl
```

2. Create a virtual environment:

```fish
python3 -m venv .venv
source .venv/bin/activate.fish   # Linux/Mac (fish shell)
```

3. Install as a global command:

```fish
pipx install -e .
```

# Usage

```fish
pdshl path/to/file.pdf     # open a specific PDF
pdshl path/to/folder       # browse PDFs in a folder
pdshl                      # browse PDFs in the current folder
```

# Keybindings

| Key | Action |
| `j` / `k` | Next / previous page |
| `g` | Go to a specific page number |
| `/` | Search (wraps around the document) |
| `n` | Jump to the next search match |
| `Escape` | Clear highlight / cancel input / close a panel |
| `+` / `-` | Zoom in / out |
| `f` | Cycle fit-page, fit-width, and actual-size views |
| `Ctrl+u` / `Ctrl+d` | Scroll up / down within a page |
| `i` | Invert colors |
| `h` | Save the current highlight to a new, annotated copy of the file |
| `o` | Toggle table of contents (if the PDF has one) |
| `q` | Quit |

# Running Tests

```fish
python3 -m pytest tests/ -v
```

23 automated tests, run automatically on every push via GitHub Actions.

# Tech Stack

- **Language:** Python 3.12
- **TUI Framework:** Textual
- **Terminal Rendering:** textual-image (kitty graphics protocol / sixel / half-block fallback)
- **PDF Engine:** PyMuPDF (MuPDF)
- **Image Processing:** Pillow
- **File Watching:** watchdog
- **Testing:** pytest, pytest-asyncio
- **CI:** GitHub Actions


