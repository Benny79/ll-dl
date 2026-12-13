# ll-dl: LLM Model Downloader

A windowed app that downloads Ollama models straight from the Ollama registry to a disk of your
choice. Nothing is installed: it needs only Python and PyQt6. Files are saved in Ollama's own
layout (`blobs/` and `manifests/`), so the folder can be copied to the LLM box as-is.

```
cd ~ && git clone https://github.com/Benny79/ll-dl
cd ~/ll-dl && ./modeldl.sh
```

* **Models tab:** every model with its size, status, a progress bar and its own Download button
  (Resume if it was stopped). *Download all* queues the rest. *Add model* adds any Ollama name.
  The download folder is shown at the top with a *Change folder* button.
* **Settings tab:** the download folder (also *Find disk labeled…*), a speed limit in MB/s that
  applies instantly even mid-download, and the checksum check.
* **Check updates:** fetches from this repo and fast-forwards. Settings live in
  `~/.config/llm-model-downloader`, so updating never touches them.
* The model list is `modeldl/models.json`.
  `cd ~/ll-dl && ./modeldl.sh install-shortcut` adds a launcher to the application menu (in the Homebrew group if you have one).

Tests: `cd ~/ll-dl && python3 -m unittest discover -s tests`
