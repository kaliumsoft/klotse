# Klotse website

A static user guide with screenshots. It is plain HTML and CSS, with no scripts and no build step.

- `index.html`: the guide.
- `developers.html`: plugins, versions and contributing.
- `styles.css`: the styles of both pages.
- `assets/`: the fonts (SIL Open Font License, texts beside them), the Klotse logo and the Kalium Software logo.
- `screenshots/`: the pictures the guide uses. Their data is invented.

## Brand

The site follows the Kalium Software guidelines (`brand/guidelines.html` in https://github.com/kaliumsoft/website): lilac, cobalt, ink and mist as flat colours, Familjen Grotesk and Hanken Grotesk, and the spectrum strip above the footer. The dark mode is not in those guidelines; it uses the same colours on ink. Copy the fonts and the Kalium logo from that repository, and do not redraw them. The Klotse logo keeps its own colours.

In the text, say what Klotse does and name its limits. Leave out superlatives and claims the source code cannot back.

## View it locally

Open `web/index.html` in a browser. Everything is relative, so it also works from any folder.

## Publish

Each push to `master` that changes `web/` publishes it to https://klotse.kaliumsoft.dev/ (`.github/workflows/pages.yml`).

## Regenerate the new screenshots

From the checkout, run:

```sh
PYTHONPATH=src python scripts/capture_guide_screenshots.py
```

The script renders the main window, the Details YAML view, the Source… dialog, the Port forwards tab, the Metrics query window and the Add clusters from the cloud dialog, offscreen and with invented data. The cloud dialog uses a fake AWS CLI, so no cloud is contacted. It writes them to `web/screenshots/`. The older screenshots (`08`–`11`) are copies of the ones in `screens/`, which `scripts/capture_screenshots.py` produces.

Screenshots of a real cluster would show real names and data, so keep them out of the repository.
