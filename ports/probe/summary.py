"""summary.py FOLDER... [--must NAME]: the probes' reports side by side, as a table (into the run's own
summary too); fails when one that must work didn't."""

import glob
import json
import os
import sys

KEYS = ("gtk", "renderer", "opengl", "surface", "monitor", "decoder", "adb", "first pictures after", "came a second", "came right after another", "decoded a second", "shown a second",
        "painted a second", "drawing ms, middle", "frame made",
        "decode ms, middle", "decode ms, 95 of 100", "cpu percent of one core", "live touch",
        "the phone heard", "the phone sent", "adb took", "apps listed", "a file there and back", "an app's window")
args = sys.argv[1:]
must = args[args.index("--must") + 1] if "--must" in args else None
folders = args[:args.index("--must")] if must else args
lines, reports = [], {}
for folder in folders:
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        with open(path, encoding="utf-8") as file:
            reports[f"{folder}/{os.path.basename(path)[:-5]}"] = json.load(file)
for name, report in reports.items():
    lines += [f"### {name}: {'worked' if not report['errors'] else 'FAILED'}", "",
              "; ".join(f"{key} **{report[key]}**" for key in KEYS if key in report), ""]
    lines += [f"{note}\n" for note in report.get("notes", [])]
    lines += [f"    {line}" for error in report["errors"] for line in error.strip().splitlines()[-6:]] + [""]
text = "\n".join(lines) or "no reports at all"
print(text)
if os.environ.get("GITHUB_STEP_SUMMARY"):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(text + "\n")
wanted = [name for name in reports if not must or os.path.basename(name) == must]
sys.exit(0 if wanted and not any(reports[name]["errors"] for name in wanted) else 1)
