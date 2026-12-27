import json
import os
import re
from urllib.parse import urlparse, parse_qs
import requests

SOURCE_URL = (
    "https://raw.githubusercontent.com/sm-monirulislam/"
    "Upcoming-and-Live-Sports-Data/refs/heads/main/Sports_data.m3u"
)

OUTPUT_M3U = "playlist.m3u"
STATE_FILE = "seen_state.json"

EXCLUDE_KEYWORDS = ["willow", "hd server", "sd server"]
GROUP_KEYWORDS = ["cricket", "football", "ক্রিকেট", "ফুটবল"]


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "seen_urls": [],
        "seen_names": [],
        "name_counts": {},
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_existing_playlist_sets():
    existing_urls = set()
    existing_names = set()
    if not os.path.exists(OUTPUT_M3U):
        return existing_urls, existing_names

    with open(OUTPUT_M3U, "r", encoding="utf-8", errors="ignore") as f:
        lines = [line.strip() for line in f if line.strip()]

    for i, line in enumerate(lines):
        if line.startswith("#EXTINF:"):
            name = line.split(",", 1)[1].strip() if "," in line else ""
            existing_names.add(name.lower())
        elif not line.startswith("#"):
            # Collect URL + nearby KODIPROP key signature
            prev_props = []
            j = i - 1
            while j >= 0 and lines[j].startswith("#KODIPROP:"):
                prev_props.append(lines[j])
                j -= 1
            prev_props.reverse()
            sig = make_stream_signature(line, prev_props)
            existing_urls.add(sig)

    return existing_urls, existing_names


def make_stream_signature(url, kodiprops):
    clean_url = url.strip()
    key_part = ""
    for prop in kodiprops:
        if "key" in prop.lower() or "license" in prop.lower():
            key_part += "|" + prop.strip()
    # Also check query params if key is in URL
    parsed = urlparse(clean_url)
    qs = parse_qs(parsed.query)
    for k in sorted(qs.keys()):
        if "key" in k.lower() or "drm" in k.lower():
            key_part += f"|{k}={','.join(qs[k])}"
    return f"{clean_url}{key_part}"


def has_mpd_and_key(url, kodiprops):
    url_lower = url.lower()
    is_mpd = ".mpd" in url_lower
    if not is_mpd:
        return False

    props_text = "\n".join(kodiprops).lower()
    has_prop_key = (
        "license_key" in props_text
        or "clearkey" in props_text
        or "drm" in props_text
        or "key" in props_text
    )
    has_url_key = bool(re.search(r"(key|kid|drm|license)=", url_lower))
    return has_prop_key or has_url_key


def clean_channel_name(raw_name):
    name = re.sub(r"\s+", " ", raw_name).strip()

    # "Modena vs Palermo - SERIE BKT AQ" -> "SERIE BKT AQ"
    if " - " in name:
        parts = name.rsplit(" - ", 1)
        left, right = parts[0].strip(), parts[1].strip()
        if re.search(r"\bvs\.?\b", left, flags=re.IGNORECASE) and "aq" in right.lower():
            name = right
        elif "aq" in right.lower() and len(right) <= 40:
            name = right

    # Fallback if still has "vs" before AQ
    if re.search(r"\bvs\.?\b", name, flags=re.IGNORECASE):
        m = re.search(r"[-–|:]\s*([^-–|:]*\bAQ\b.*)$", name, flags=re.IGNORECASE)
        if m:
            name = m.group(1).strip()

    return re.sub(r"\s+", " ", name).strip()


def extract_group_title(extinf_line):
    m = re.search(r'group-title="([^"]*)"', extinf_line, flags=re.IGNORECASE)
    return m.group(1).strip() if m else ""


def parse_m3u(content):
    lines = [line.rstrip("\r\n") for line in content.splitlines() if line.strip()]
    entries = []
    current_extinf = None
    current_props = []

    for line in lines:
        s = line.strip()
        if s.startswith("#EXTINF:"):
            current_extinf = s
            current_props = []
        elif s.startswith("#KODIPROP:"):
            if current_extinf is not None:
                current_props.append(s)
        elif s.startswith("#"):
            continue
        else:
            if current_extinf is not None:
                entries.append((current_extinf, current_props, s))
                current_extinf = None
                current_props = []

    return entries


def main():
    resp = requests.get(SOURCE_URL, timeout=30)
    resp.raise_for_status()
    entries = parse_m3u(resp.text)

    state = load_state()
    existing_urls, existing_names = load_existing_playlist_sets()

    seen_urls = set(state.get("seen_urls", [])) | existing_urls
    seen_names = set(n.lower() for n in state.get("seen_names", [])) | existing_names
    name_counts = dict(state.get("name_counts", {}))

    # Load existing playlist lines so we can append safely
    playlist_blocks = []
    if os.path.exists(OUTPUT_M3U):
        with open(OUTPUT_M3U, "r", encoding="utf-8", errors="ignore") as f:
            raw_existing = f.read().strip()
        if raw_existing:
            playlist_blocks.append(raw_existing)
    else:
        playlist_blocks.append("#EXTM3U")

    added_count = 0

    for extinf, props, url in entries:
        group = extract_group_title(extinf).lower()
        if not any(g in group for g in GROUP_KEYWORDS):
            continue

        raw_name = extinf.split(",", 1)[1].strip() if "," in extinf else ""
        raw_name_lower = raw_name.lower()

        # Exclude unwanted channels
        if any(ex in raw_name_lower for ex in EXCLUDE_KEYWORDS):
            continue

        # Must contain AQ
        if not re.search(r"\baq\b", raw_name, flags=re.IGNORECASE):
            continue

        # Must be MPD with key
        if not has_mpd_and_key(url, props):
            continue

        sig = make_stream_signature(url, props)
        if sig in seen_urls:
            continue

        base_name = clean_channel_name(raw_name)
        if not base_name:
            continue

        base_key = base_name.lower()

        # Avoid duplicate channel name in playlist; if same name has different link, number it 1, 2, 3...
        if base_key in seen_names:
            count = name_counts.get(base_key, 1) + 1
            name_counts[base_key] = count
            final_name = f"{base_name} {count}"
            # If numbered name also already exists, increment until unique
            while final_name.lower() in seen_names:
                count += 1
                name_counts[base_key] = count
                final_name = f"{base_name} {count}"
        else:
            name_counts[base_key] = 1
            final_name = base_name

        # Rebuild clean EXTINF keeping group-title if present
        group_match = re.search(r'group-title="([^"]*)"', extinf, flags=re.IGNORECASE)
        group_attr = f' group-title="{group_match.group(1)}"' if group_match else ""
        new_extinf = f'#EXTINF:-1{group_attr},{final_name}'

        block_lines = [new_extinf] + props + [url]
        playlist_blocks.append("\n".join(block_lines))

        seen_urls.add(sig)
        seen_names.add(final_name.lower())
        added_count += 1

    with open(OUTPUT_M3U, "w", encoding="utf-8") as f:
        f.write("\n".join(playlist_blocks) + "\n")

    state["seen_urls"] = sorted(seen_urls)
    state["seen_names"] = sorted(seen_names)
    state["name_counts"] = name_counts
    save_state(state)

    print(f"Done. Added {added_count} new MPD+KEY AQ channels.")


if __name__ == "__main__":
    main()
