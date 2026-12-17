"""Refresh aggregate stats, or run with --offline to render the saved CSV."""

import argparse
import csv
import json
import re
import subprocess
from collections import Counter
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "stats.csv"


class Logbook(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        if data.strip():
            self.parts.append(" ".join(data.split()))


def skydiving():
    page = Logbook()
    html = fetch("https://optocloud.no/skydiving")
    page.feed(html)
    stats = {}
    for label, pattern in {
        "Jumps": r"[1-9][0-9,]*",
        "Total freefall": r"(?:[0-9]+[hms] ){0,2}[0-9]+[hms]",
    }.items():
        index = page.parts.index(label)
        if not index or not re.fullmatch(pattern, page.parts[index - 1]):
            raise ValueError(f"Unexpected value for {label}")
        stats[label] = page.parts[index - 1]
    stats["License"] = next(s for s in page.parts if re.fullmatch(r"[A-D]-license", s))
    # Deployment heights are in the page's embedded logbook, not the summary.
    records = {}
    for record in re.split(r'\{number:(?=\d+,date:)', html)[1:]:
        number = int(record.split(",", 1)[0])
        zone = re.search(r'dropzone:\{id:"([^"]+)"', record)
        heights = re.search(r'altitudeFt:(\d+),deployFt:(\d+|null),', record)
        if zone and heights:
            records[number] = [zone[1], int(heights[1]), json.loads(heights[2])]
    total = int(stats["Jumps"].replace(",", ""))
    recent = {n: json.dumps(records[n], ensure_ascii=False) for n in range(max(1, total-19), total+1)}
    return stats, recent


def fetch(url):
    request = Request(url, headers={
        "User-Agent": "OptoCloud-Profile/1.0 (+https://github.com/OptoCloud/OptoCloud)",
    })
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def activity():
    # Use GitHub's profile calendar window, including any anonymous contributions.
    query = """
    query {
      user(login: "OptoCloud") {
        contributionsCollection {
          totalCommitContributions
          totalPullRequestContributions
          restrictedContributionsCount
          contributionCalendar {
            totalContributions
            weeks { firstDay contributionDays { contributionCount } }
          }
        }
      }
    }
    """
    result = subprocess.check_output(["gh", "api", "graphql", "-f", f"query={query}"])
    collection = json.loads(result)["data"]["user"]["contributionsCollection"]
    calendar = collection["contributionCalendar"]
    weeks = {
        week["firstDay"]: sum(day["contributionCount"] for day in week["contributionDays"])
        for week in calendar["weeks"]
    }
    # Restricted contributions are already in the calendar. Never add them twice.
    if not weeks or sum(weeks.values()) != calendar["totalContributions"]:
        raise ValueError("Incomplete contribution calendar")
    return {
        "Contributions": calendar["totalContributions"],
        "Restricted": collection["restrictedContributionsCount"],
        "Commits": collection["totalCommitContributions"],
        "Pull requests": collection["totalPullRequestContributions"],
    }, weeks


# Only explicit topics describe authorship. Original work can still use AI.
TOPICS = {
    "no-ai": ({"no-ai"}, "#4ddac5"),
    "ai-assisted": ({"ai-assisted"}, "#68aaff"),
    "vibecoded": ({"vibecoded"}, "#b698ff"),
    "Mixed": (set(), "#ef91bb"),
    "Unspecified": (set(), "#8493a6"),
}


def authorship(topics):
    matches = [name for name, (tags, _) in TOPICS.items() if tags.intersection(topics)]
    if len(matches) > 1:
        return "Mixed"
    return matches[0] if matches else "Unspecified"


def repository_stats(repos):
    config = json.loads((ROOT / "repository-labels.json").read_text(encoding="utf-8"))
    excluded = {entry["id"] for entry in config["excluded"]}
    repos = [r for r in repos if r["node_id"] not in excluded]
    # GitHub topics on archived repos stay untouched. Only count public API results.
    overrides = {r.get("id", r.get("name")): r["topic"] for r in config["archived"]}
    originals = [r for r in repos if not r["fork"]]
    current = [r for r in originals if not r["archived"]]
    stats = {
        "Forks": len(repos) - len(originals),
        "Archived": len(originals) - len(current),
        "Unarchived": len(current),
    }
    topics = Counter(authorship(r["topics"]) for r in current)
    archived = Counter(
        overrides.get(r["node_id"]) or overrides.get(r["name"]) or authorship(r["topics"])
        for r in originals if r["archived"]
    )
    return stats, topics, archived


def github():
    url = "https://api.github.com/users/OptoCloud"
    user = json.loads(fetch(url))
    repos = []
    for page in range(1, 2 + user["public_repos"] // 100):
        batch = json.loads(fetch(f"{url}/repos?type=owner&per_page=100&page={page}"))
        repos.extend(batch)
        if len(batch) < 100:
            break
    if len(repos) != user["public_repos"]:
        raise ValueError("Incomplete repository list")
    return repository_stats(repos)


def refresh():
    from count_lines import count_lines

    stats, topics, archived = github()
    config = json.loads((ROOT / "repository-labels.json").read_text(encoding="utf-8"))
    languages = count_lines({entry["id"] for entry in config["excluded"]})
    totals, weeks = activity()
    stats.update(totals)
    jumps, recent = skydiving()
    with DATA.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(["source", "metric", "value"])
        for source, values in [
            ("github", stats), ("weekly", weeks), ("language", languages),
            ("topic", topics), ("archived_topic", archived), ("skydiving", jumps),
            ("jump", recent),
        ]:
            for key, value in sorted(values.items()):
                writer.writerow([source, key, value])


def label(x, y, value, style="", anchor="start"):
    return (f'<text x="{x}" y="{y}" class="{style}" text-anchor="{anchor}">'
            f'{escape(str(value))}</text>')


def weekly_chart(weeks):
    # Absolute week coordinates keep older bars unchanged when the window slides.
    start = date.fromisoformat(min(weeks)).toordinal() // 7
    peak = max(1, max(weeks.values()))
    lines = [
        f'<svg x="22" y="113" width="400" height="54" viewBox="{start*8} 0 {8*len(weeks)} {peak}" preserveAspectRatio="none">',
        f'<g transform="translate(0 {peak}) scale(1 -1)" fill="#47c5aa">',
    ]
    for day, count in sorted(weeks.items()):
        x = date.fromisoformat(day).toordinal() // 7 * 8
        lines.append(f'<rect x="{x}" width="6" height="{count}" rx="1"><title>{day} · {count}</title></rect>')
    return [*lines, '</g></svg>']


def language_chart(counts):
    groups = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:6]
    colors = ["#b698ff", "#68aaff", "#4ddac5", "#f7ca69", "#ef91bb", "#8493a6"]
    lines = []
    for i, (name, count) in enumerate(groups):
        y = 55 + 21*i
        width = 78 * count / groups[0][1]
        lines.extend([
            label(466, y, name),
            f'<rect x="552" y="{y-9}" width="78" height="7" rx="3" fill="#242e3c"/>',
            f'<rect x="552" y="{y-9}" width="{width:.1f}" height="7" rx="3" fill="{colors[i]}"/>',
            label(697, y, f"{count:,}", "strong", "end"),
        ])
    return lines


def topic_chart(topics):
    groups = [(name, color, topics[name]) for name, (_, color) in TOPICS.items() if topics.get(name)]
    if not groups:
        return []
    lines = []
    x = 22
    for i, (name, color, count) in enumerate(groups):
        width = 676 * count / sum(topics.values())
        cx = 27 + i * 676 / len(groups)
        lines.extend([
            f'<rect x="{x:.1f}" y="247" width="{max(.5, width-2):.1f}" height="7" rx="2" fill="{color}"/>',
            f'<circle cx="{cx:.1f}" cy="273" r="4" fill="{color}"/>',
            label(round(cx+10), 278, f"{name} {count}", "muted"),
        ])
        x += width
    return lines


def jump_chart(records):
    # Keep the same color for each dropzone as the window advances.
    colors = {"TøFSK": "#55ddc2", "GFSK": "#c3a1ff", "SFSK": "#64adff", "SKYTIME": "#f7c76d"}
    zones = list(dict.fromkeys(zone for zone, _, _ in records.values()))
    legend = [zone for zone in colors if zone in zones]
    if any(zone not in colors for zone in zones):
        legend.append("Other")
    scale = 31 / max(exit_ft for _, exit_ft, _ in records.values())
    lines = [
        label(346, 313, f"Last {len(records)} jumps", "muted"),
        label(604, 313, "Exit", "muted", "end"),
        '<path d="M612 308h12m-4-4 4 4-4 4" fill="none" stroke="#62ddc1" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>',
        label(698, 313, "deployment", "muted", "end"),
        f'<g transform="translate({350-18*min(records)} 352)">',
    ]
    for number, (zone, exit_ft, deploy_ft) in sorted(records.items()):
        color = colors.get(zone, "#ef91bb")
        y = -exit_ft * scale
        lines.append(f'<g transform="translate({18*number} 0)"><title>#{number} · {escape(zone)}</title>')
        if deploy_ft is not None:
            bottom = -deploy_ft * scale
            lines.append(f'<path d="M0 {y:.1f}V{bottom:.1f}" stroke="{color}" stroke-opacity=".7" stroke-width="2.6"/>')
            lines.append(f'<circle cy="{bottom:.1f}" r="2" fill="#fff"/>')
        lines.append(f'<circle cy="{y:.1f}" r="2.6" fill="{color}"/></g>')
    lines.append('</g>')
    for i, zone in enumerate(legend):
        x = 350 + i * (353 // len(legend))
        lines.append(f'<circle cx="{x}" cy="363" r="3" fill="{colors.get(zone, "#ef91bb")}"/>')
        lines.append(label(x+7, 367, zone, "muted"))
    return lines


def render():
    data = {"github": {}, "weekly": {}, "language": {}, "topic": {}, "archived_topic": {}, "skydiving": {}, "jump": {}}
    with DATA.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            data[row["source"]][row["metric"]] = row["value"]
    stats = {key: int(value) for key, value in data["github"].items()}
    weeks = {key: int(value) for key, value in data["weekly"].items()}
    languages = {key: int(value) for key, value in data["language"].items()}
    topics = Counter({key: int(value) for key, value in data["topic"].items()})
    if sum(topics.values()) != stats["Unarchived"]:
        raise ValueError("Topic counts do not match unarchived originals")
    archived = {key: int(value) for key, value in data["archived_topic"].items()}
    if sum(archived.values()) != stats["Archived"]:
        raise ValueError("Archive counts do not match archived originals")
    topics.update(archived)
    jumps = data["skydiving"]
    records = {int(key): json.loads(value) for key, value in data["jump"].items()}
    if sum(weeks.values()) != stats["Contributions"]:
        raise ValueError("Weekly counts do not match the calendar")
    lines = [
        label(22, 30, "GitHub · past year", "strong"),
        label(422, 30, "Includes private activity", "accent", "end"),
    ]
    for x, key in [(22, "Contributions"), (177, "Commits"), (308, "Pull requests")]:
        lines.extend([label(x, 69, f"{stats[key]:,}", "number"), label(x, 90, key, "muted")])
    recent = dict(sorted(weeks.items())[-26:])
    lines.append('<path d="M22 168H422" stroke="#344452"/>')
    lines.extend(weekly_chart(recent))
    lines.extend([
        label(22, 191, "Contributions · last 26 weeks", "muted"),
        label(422, 191, f"Peak {max(recent.values()):,} / week", "accent", "end"),
        label(466, 30, "Top languages", "strong"),
        label(698, 30, "Lines of code", "muted", "end"),
        *language_chart(languages),
        label(466, 191, "Private + archived repos included", "muted"),
    ])
    # Keep the grid inside one image so GitHub cannot wrap its columns.
    # Transparent margins separate the linked images above and below this grid.
    gap = 4.2  # 70% of the original 6 units at the SVG design width
    write_panel("github", "GitHub activity, languages and AI disclosure", (0, -gap, 720, 295 + 3 * gap), [
        background(0, 0, 443, 209),
        background(443 + gap, 0, 277 - gap, 209),
        background(0, 209 + gap, 720, 86),
        *lines,
        f'<g transform="translate(0 {gap})">',
        label(22, 233, f'AI disclosure · {sum(topics.values())} public repos', "strong"),
        label(698, 233, f'Includes {stats["Archived"]} archived · excludes {stats["Forks"]} forks', "muted", "end"),
        *topic_chart(topics),
        '</g>',
    ])
    write_panel("skydiving", "Skydiving logbook", (0, 295, 720, 83), [
        background(0, 295, 720, 83),
        '<desc>Skydiving by Juan Pablo Bravo, Noun Project, https://thenounproject.com/icon/skydiving-26955/ — adapted with Twin Otter and rig detail.</desc>',
        '<g transform="translate(17 310) scale(.51)" fill="#62ddc1">',
        '<g transform="translate(39 22.5) rotate(-20)">',
        '<path d="M15.6 0Q15.4-1.1 10-2.45L-2-2.65Q-8-2.4-15.6-1L-21-.6L-22 0L-21 .6L-15.6 1Q-8 2.4-2 2.65L10 2.45Q15.4 1.1 15.6 0Z"/>',
        '<path d="M-2.3 0V-21L-1-21.8 2-22V22L-1 21.8 -2.3 21ZM-18-7.2H-15L-15.5-4V4L-15 7.2H-18Z"/>',
        '<path d="M-3-6.2L0-7.6H5.5L7.6-6.2 5.5-4.8H0ZM-3 6.2L0 4.8H5.5L7.6 6.2 5.5 7.6H0Z"/>',
        '<path d="M6.3-9.3v6.2M6.3 3.1v6.2" stroke="#62ddc1" stroke-width="1.3"/>',
        '</g>',
        '<path d="M29 40Q41 51 46 64L43 65.5Q41 53 29 40M35 38Q48 48 51.5 61L48.7 62.5Q46 50 35 38"/>',
        '<circle cx="75.7" cy="68" r="7.1"/>',
        '<path d="M9.2 79.8L12.2 75.5 27.3 85.7 36.9 82.9Q35 74.4 42.7 70L53.6 63.6 56.5 70 48 77.2 59 71.1 55.3 62.2 63.1 45.5 66.8 46.9 61.6 62.7 66.1 72.2 63.8 65.5Q69 71.4 68.8 76.1L76 81.1 90 79.8 90.8 83.8 76.4 87.3Q74.9 87.6 73.8 86.7L65.8 81.1 32.5 99.5Q30.8 100.3 29 99.5L12 90.7 14 86.6 30.6 92.8 39.3 88 30.7 90.1 14.7 84.6Z"/>',
        '</g>',
        label(82, 333, f'{jumps["Jumps"]} jumps', "strong"),
        label(82, 353, jumps["License"], "accent"),
        label(197, 333, jumps["Total freefall"], "strong"),
        label(197, 353, "Total freefall", "muted"),
        '<path d="M313 310V363" stroke="#233b58"/>',
        *jump_chart(records),
    ])


def background(x, y, width, height):
    return (f'<rect x="{x+.5}" y="{y+.5}" width="{width-1}" height="{height-1}" '
            'rx="11" fill="#0c1c33" stroke="#233b58"/>')


def write_panel(name, title, bounds, content):
    x, y, width, height = bounds
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="{x} {y} {width} {height}">',
        f'<title>{title}</title>',
        '<style>',
        'text{font:14px Arial,sans-serif;fill:#cbd5e1}',
        '.strong,.number{font-weight:700;fill:#f0f6fc}.number{font-size:28px}',
        '.muted{fill:#a4b3c7;font-size:13px}.accent{fill:#62ddc1;font-size:13px}',
        '</style>',
        *content,
        '</svg>', '',
    ]
    (ROOT / "assets").mkdir(exist_ok=True)
    (ROOT / "assets" / f"{name}.svg").write_text("\n".join(svg), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    if not parser.parse_args().offline:
        refresh()
    render()
