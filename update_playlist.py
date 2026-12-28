import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlparse
import requests

SOURCE_URL = (
    "https://raw.githubusercontent.com/sm-monirulislam/"
    "Upcoming-and-Live-Sports-Data/refs/heads/main/Sports_data.m3u"
)

OUTPUT_M3U = "playlist.m3u"
STATE_FILE = "seen_state.json"

# যেসব চ্যানেলের নাম এখানে দেবেন, সেগুলো সোর্স থেকেও আসবে না এবং প্লেলিস্ট থেকেও বাদ যাবে
BLOCKED_CHANNELS = [
    "willow",
    "hd server",
    "sd server",
    # উদাহরণ: "star sports", "ten cricket"
]

# স্পেশাল চ্যানেল: এগুলো পেলে নিবে (ভিন্ন লিংক/key হলে যতবারই আসুক), একই লিংক/key নিবে না
SPECIAL_CHANNELS = [
    "fubo sports",
]

REQUEST_TIMEOUT = 10
CHECK_WORKERS = 12


def normalize_text(s):
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def is_blocked_channel(name):
    n = normalize_text(name)
    return any(normalize_text(b) in n for b in BLOCKED_CHANNELS if b.strip())


def is_special_channel(name):
    n = normalize_text(name)
    return any(normalize_text(s) in n for s in SPECIAL_CHANNELS if s.strip())


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "seen_urls": [],
        "name_counts": {},
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def make_stream_signature(url, kodiprops):
    clean_url = url.strip()
    key_part = ""
    for prop in kodiprops:
        p_low = prop.lower()
        if "key" in p_low or "license" in p_low or "drm" in p_low:
            key_part += "|" + prop.strip()
    parsed = urlparse(clean_url)
    qs = parse_qs(parsed.query)
    for k in sorted(qs.keys()):
        if "key" in k.lower() or "drm" in k.lower() or "kid" in k.lower():
            key_part += f"|{k}={','.join(qs[k])}"
    return f"{clean_url}{key_part}"


def has_mpd_and_key(url, kodiprops):
    url_lower = url.lower()
    if ".mpd" not in url_lower:
        return False

    props_text = "\n".join(kodiprops).lower()
    has_prop_key = any(
        token in props_text
        for token in ["license_key", "clearkey", "drm", "key"]
    )
    has_url_key = bool(re.search(r"(key|kid|drm|license)=", url_lower))
    return has_prop_key or has_url_key


def clean_channel_name(raw_name):
    name = re.sub(r"\s+", " ", raw_name).strip()

    # "South Africa vs England - FANCODE - AQ" -> "FANCODE AQ"
    # "Modena vs Palermo - SERIE BKT AQ" -> "SERIE BKT AQ"
    parts = [p.strip() for p in re.split(r"\s+[-–|:]\s*", name) if p.strip()]

    if len(parts) >= 2:
        if re.search(r"\bvs\.?\b", parts[0], flags=re.IGNORECASE):
            parts = parts[1:]

        if len(parts) >= 2 and parts[-1].upper() == "AQ":
            name = f"{parts[-2]} AQ"
        else:
            name = " ".join(parts)

    name = re.sub(r"\s+", " ", name).strip()

    # কোনোভাবেই নাম শুধু "AQ" হতে পারবে না
    if name.upper() == "AQ":
        fallback = re.sub(r"\s*[-–|:]\s*", " ", raw_name).strip()
        return re.sub(r"\s+", " ", fallback)

    return name


def extract_group_title(extinf_line):
    m = re.search(r'group-title="([^"]*)"', extinf_line, flags=re.IGNORECASE)
    return m.group(1).strip() if m else ""


def parse_m3u_blocks(content):
    lines = [line.rstrip("\r\n") for line in content.splitlines() if line.strip()]
    blocks = []
    current_extinf = None
    current_props = []

    for line in lines:
        s = line.strip()
        if s.startswith("#EXTM3U"):
            continue
        if s.startswith("#EXTINF:"):
            current_extinf = s
            current_props = []
        elif s.startswith("#KODIPROP:") or s.startswith("#EXTVLCOPT:"):
            if current_extinf is not None:
                current_props.append(s)
        elif s.startswith("#"):
            continue
        else:
            if current_extinf is not None:
                name = current_extinf.split(",", 1)[1].strip() if "," in current_extinf else ""
                group = extract_group_title(current_extinf)
                blocks.append({
                    "extinf": current_extinf,
                    "group": group,
                    "props": current_props,
                    "url": s,
                    "name": name,
                    "sig": make_stream_signature(s, current_props),
                })
                current_extinf = None
                current_props = []

    return blocks


def is_stream_alive(url):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "*/*",
    }
    try:
        resp = requests.head(url, headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if resp.status_code in (200, 206):
            return True
        if resp.status_code in (403, 405):
            g_headers = dict(headers)
            g_headers["Range"] = "bytes=0-1024"
            g_resp = requests.get(
                url, headers=g_headers, timeout=REQUEST_TIMEOUT, stream=True, allow_redirects=True
            )
            ok = g_resp.status_code in (200, 206)
            g_resp.close()
            return ok
        return False
    except requests.RequestException:
        return False


def filter_alive_existing_blocks(existing_blocks):
    if not existing_blocks:
        return []

    alive_flags = {}
    with ThreadPoolExecutor(max_workers=CHECK_WORKERS) as executor:
        future_map = {
            executor.submit(is_stream_alive, blk["url"]): idx
            for idx, blk in enumerate(existing_blocks)
        }
        for fut in as_completed(future_map):
            idx = future_map[fut]
            try:
                alive_flags[idx] = fut.result()
            except Exception:
                alive_flags[idx] = False

    kept = []
    for idx, blk in enumerate(existing_blocks):
        if is_blocked_channel(blk["name"]):
            continue
        if alive_flags.get(idx, False):
            kept.append(blk)
    return kept


def main():
    resp = requests.get(SOURCE_URL, timeout=30)
    resp.raise_for_status()
    source_blocks = parse_m3u_blocks(resp.text)

    state = load_state()
    seen_urls = set(state.get("seen_urls", []))
    name_counts = dict(state.get("name_counts", {}))

    existing_blocks = []
    if os.path.exists(OUTPUT_M3U):
        with open(OUTPUT_M3U, "r", encoding="utf-8", errors="ignore") as f:
            existing_blocks = parse_m3u_blocks(f.read())

    # ১. আগের প্লেলিস্টের blocked ও dead লিংক বাদ দিয়ে সচলগুলো রাখা
    kept_blocks = filter_alive_existing_blocks(existing_blocks)

    active_sigs = {blk["sig"] for blk in kept_blocks}
    seen_urls |= active_sigs

    used_names = set()
    rebuilt_counts = {}
    for blk in kept_blocks:
        low_name = blk["name"].lower()
        used_names.add(low_name)
        base = re.sub(r"\s+\d+$", "", blk["name"]).strip().lower()
        rebuilt_counts[base] = max(rebuilt_counts.get(base, 0), 1)

    for k, v in name_counts.items():
        if k in rebuilt_counts:
            rebuilt_counts[k] = max(rebuilt_counts[k], v)

    # ২. সোর্স থেকে নতুন MPD+KEY চ্যানেল যোগ করা (সব গ্রুপ)
    added_count = 0
    for blk in source_blocks:
        if is_blocked_channel(blk["name"]):
            continue
        if not has_mpd_and_key(blk["url"], blk["props"]):
            continue

        special = is_special_channel(blk["name"])

        if special:
            if blk["sig"] in active_sigs:
                continue
        else:
            if blk["sig"] in seen_urls:
                continue

        base_name = clean_channel_name(blk["name"])
        if not base_name or is_blocked_channel(base_name):
            continue

        base_key = base_name.lower()
        if base_key in used_names:
            count = rebuilt_counts.get(base_key, 1) + 1
            final_name = f"{base_name} {count}"
            while final_name.lower() in used_names:
                count += 1
                final_name = f"{base_name} {count}"
            rebuilt_counts[base_key] = count
        else:
            rebuilt_counts[base_key] = 1
            final_name = base_name

        group_attr = f' group-title="{blk["group"]}"' if blk["group"] else ""
        new_extinf = f"#EXTINF:-1{group_attr},{final_name}"
        kept_blocks.append({
            "extinf": new_extinf,
            "group": blk["group"],
            "props": [p for p in blk["props"] if p.startswith("#KODIPROP:")],
            "url": blk["url"],
            "name": final_name,
            "sig": blk["sig"],
        })

        active_sigs.add(blk["sig"])
        seen_urls.add(blk["sig"])
        used_names.add(final_name.lower())
        added_count += 1

    # ৩. playlist.m3u লেখা
    out_lines = ["#EXTM3U"]
    for blk in kept_blocks:
        out_lines.append(blk["extinf"])
        out_lines.extend(blk["props"])
        out_lines.append(blk["url"])

    with open(OUTPUT_M3U, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines) + "\n")

    state["seen_urls"] = sorted(seen_urls)
    state["name_counts"] = rebuilt_counts
    save_state(state)

    print(
        f"Done. Kept {len(kept_blocks) - added_count} alive channels, "
        f"added {added_count} new MPD+KEY channels."
    )


if __name__ == "__main__":
    main()
