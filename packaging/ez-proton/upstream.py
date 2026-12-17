"""Show new commits to review against the pinned sources. Never pulls or applies them."""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ezgd.platform.ez_proton import SOURCE

REPOS = {
    "GE": ("GloriousEggroll/proton-ge-custom", SOURCE),
    "Wine": ("ValveSoftware/wine", "7f082c6bc0fefc57c20b6081f65046a22ee8441e"),
    "DXVK": ("doitsujin/dxvk", "167f9de161a4f1b71a5e53f6202ac3d241952ae1"),
    "VKD3D": ("HansKristian-Work/vkd3d-proton", "91320c71a02fcd8852d427c73c8e7cd2351cdb14"),
    "Proton": ("ValveSoftware/Proton", None),
}


def review(name, repo, pin):
    url = "https://github.com/" + repo
    refs = subprocess.check_output(["git", "ls-remote", url, "HEAD", "refs/heads/experimental_*"],
                                   timeout=45, text=True)
    branches = dict(line.split()[::-1] for line in refs.splitlines())
    head = branches["HEAD"]
    if name == "Proton":
        candidates = [k for k in branches if k.startswith("refs/heads/experimental_")]
        if candidates:
            head = branches[max(candidates, key=lambda k: [int(i) for i in k.split("_")[-1].split(".") if i.isdigit()])]
    print(name, head, flush=True)
    if head == pin:
        return
    path = f"compare/{pin}...{head}" if pin else f"commits?sha={head}"
    print(f"{url}/compare/{pin}...{head}" if pin else f"{url}/commits/{head}")
    with urlopen(f"https://api.github.com/repos/{repo}/{path}&per_page=20" if not pin else
                 f"https://api.github.com/repos/{repo}/{path}?per_page=20", timeout=30) as response:
        data = json.load(response)
    commits = data["commits"] if pin else data
    for commit in commits:
        title = commit["commit"]["message"].splitlines()[0]
        print(commit["sha"][:12], "".join(c for c in title if c.isprintable())[:140])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--component", choices=REPOS)
    options = parser.parse_args()
    failed = False
    for name, source in REPOS.items():
        if not options.component or name == options.component:
            try:
                review(name, *source)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                print(f"Review unavailable for {name}: {exc}", file=sys.stderr)
                failed = True
    sys.exit(int(failed))
