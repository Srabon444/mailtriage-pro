import argparse
import os
import shutil
import subprocess
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
CAPTION_JS = """text => {
  let el = document.getElementById('wt-caption');
  if (!el) {
    el = document.createElement('div');
    el.id = 'wt-caption';
    Object.assign(el.style, {position: 'fixed', left: '50%', bottom: '28px', transform: 'translateX(-50%)',
      maxWidth: '980px', padding: '14px 22px', borderRadius: '12px', background: 'rgba(14,13,41,.92)',
      color: '#fff', font: '600 19px/1.4 system-ui, sans-serif', zIndex: 9999, textAlign: 'center',
      boxShadow: '0 8px 30px rgba(0,0,0,.25)'});
    document.body.appendChild(el);
  }
  el.textContent = text;
  el.hidden = !text;
}"""


class Tour:
    def __init__(self, page: Page, base: str, shots: Path):
        self.page, self.base, self.shots = page, base, shots

    def say(self, text: str, hold: float = 3.2) -> None:
        self.page.evaluate(CAPTION_JS, text)
        self.page.wait_for_timeout(int(hold * 1000))

    def go(self, path: str) -> None:
        self.page.goto(self.base + path)

    def shot(self, name: str) -> None:
        self.page.evaluate(CAPTION_JS, "")
        self.page.screenshot(path=self.shots / f"{name}.png", full_page=True)

    def open_email(self, subject: str) -> None:
        self.go("/inbox")
        self.page.locator("tr", has_text=subject).locator("a").first.click()
        self.page.wait_for_load_state()

    def scroll(self, y: int) -> None:
        self.page.mouse.wheel(0, y)
        self.page.wait_for_timeout(900)


def record(base: str, user: str, password: str, shots: Path, raw: Path) -> Path:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROME") or None)
        context = browser.new_context(
            viewport={"width": 1280, "height": 720},
            record_video_dir=str(raw),
            record_video_size={"width": 1280, "height": 720},
            bypass_csp=True,
        )
        page = context.new_page()
        t = Tour(page, base, shots)

        t.go("/login")
        t.shot("login")
        t.say("MailTriage Pro reads a bank's support inbox and answers routine emails by itself.", 4)
        page.locator("input[name=username]").press_sequentially(user, delay=60)
        page.locator("input[name=password]").press_sequentially(password, delay=40)
        page.locator("button[type=submit]").click()
        page.wait_for_load_state()

        t.go("/inbox")
        t.shot("inbox")
        t.say("The worker pulled 14 demo emails over IMAP and decided each one.", 3.5)
        t.say("Clear requests got a reply with the right document. Bounces and newsletters were skipped.", 4)

        t.open_email("Bank statement needed")
        t.shot("email-both-layers")
        t.say("Keyword layer and semantic layer agree, so the reply went out on its own.", 4)
        t.scroll(500)
        t.say("The reply carries the statement form and a reference number.", 3.5)

        t.open_email("stmnt pls")
        t.say("A typo matches no keyword, but the semantic layer still finds the nearest examples.", 4.5)

        t.open_email("Very disappointed")
        t.shot("email-complaint")
        t.say("Complaints always reach a person. The customer gets an acknowledgement right away.", 4.5)

        llm = page.locator("tr", has_text="LLM tie-break")
        t.go("/inbox")
        if llm.count():
            llm.first.locator("a").first.click()
            page.wait_for_load_state()
            t.shot("email-llm")
            t.say("The layers disagreed, so a small local LLM picked one of their two candidates.", 4.5)

        t.go("/review")
        t.shot("review")
        t.say("Anything uncertain waits here for a reviewer instead of getting a wrong answer.", 4)

        t.open_email("Moving to your bank")
        t.say("The layers were too close to call, so a reviewer reads the evidence and picks the reply.", 4)
        page.locator("select[name=category]").select_option("account_opening")
        page.wait_for_timeout(800)
        t.say("Ticking 'teach' turns this email into a new example for the semantic layer.", 3.5)
        page.get_by_role("button", name="Send reply").click()
        page.wait_for_load_state()
        t.say("Reply sent, and the worker reloads its examples on the next poll.", 3)

        t.open_email("You have won")
        t.say("Spam with a prompt injection was held for review. One click dismisses it.", 3.5)
        page.get_by_role("button", name="Dismiss as spam").click()
        page.wait_for_load_state()
        page.wait_for_timeout(1200)

        t.go("/examples")
        t.shot("examples")
        t.say("Examples: the seed set plus everything reviewers taught.", 3.5)

        t.go("/rules")
        t.shot("rules")
        t.say("Rules live in one TOML file: keywords, examples, reply templates and documents.", 4)

        t.go("/eval")
        t.shot("eval")
        t.say("Measured on a held-out test set: precision with a 95% interval, coverage, complaints caught.", 5)

        t.go("/stats")
        t.shot("stats")
        t.say("Stats: auto-handled rate and the staff time it saved.", 4)
        t.say("", 0.5)

        video = Path(page.video.path())
        context.close()

        dark = browser.new_context(viewport={"width": 1280, "height": 720}, color_scheme="dark")
        page = dark.new_page()
        Tour(page, base, shots).go("/login")
        page.fill("input[name=username]", user)
        page.fill("input[name=password]", password)
        page.click("button[type=submit]")
        page.wait_for_load_state()
        dark_tour = Tour(page, base, shots)
        dark_tour.open_email("Bank statement needed")
        dark_tour.shot("email-dark")
        dark.close()
        browser.close()
        return video


def encode(webm: Path, media: Path) -> None:
    ffmpeg = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(webm)]
    subprocess.run(
        [
            *ffmpeg,
            "-c:v",
            "libx264",
            "-preset",
            "slow",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(media / "walkthrough.mp4"),
        ],
        check=True,
    )
    subprocess.run([*ffmpeg, "-ss", "8", "-frames:v", "1", str(media / "walkthrough-poster.png")], check=True)
    subprocess.run(
        [
            *ffmpeg,
            "-t",
            "24",
            "-vf",
            "fps=8,scale=800:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96[p];[b][p]paletteuse=dither=none",
            str(media / "walkthrough-preview.gif"),
        ],
        check=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Record the walkthrough video and screenshots")
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--user", default="admin")
    parser.add_argument("--password", default=os.environ.get("ADMIN_PASSWORD", ""))
    args = parser.parse_args()
    shots, media, raw = ROOT / "screenshots", ROOT / "site" / "media", ROOT / ".walkthrough-raw"
    shots.mkdir(exist_ok=True)
    media.mkdir(parents=True, exist_ok=True)
    try:
        encode(record(args.base, args.user, args.password, shots, raw), media)
    finally:
        shutil.rmtree(raw, ignore_errors=True)


if __name__ == "__main__":
    main()
