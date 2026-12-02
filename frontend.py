def search_web_images(query: str, exclude_urls: list[str] | None = None, limit: int = 3) -> list[str]:
    excluded = set(exclude_urls or [])
    found: list[str] = []
    clean_q = _clean_image_query(query)

    # 1. Wikimedia Commons image search
    try:
        wm = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": f"{clean_q} filetype:bitmap",
                "gsrnamespace": "6",
                "gsrlimit": "10",
                "prop": "imageinfo",
                "iiprop": "url",
                "iiurlwidth": "600",
                "format": "json",
            },
            headers={"User-Agent": "QueryMindAI/1.0"},
            timeout=6,
        )
        if wm.status_code == 200:
            pages = (wm.json().get("query") or {}).get("pages") or {}
            for page in pages.values():
                if not isinstance(page, dict):
                    continue
                ii_list = page.get("imageinfo") or []
                if ii_list and isinstance(ii_list[0], dict):
                    img_u = str(ii_list[0].get("thumburl") or ii_list[0].get("url") or "").strip()
                    if img_u and img_u not in excluded and img_u not in found:
                        if img_u.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                            found.append(img_u)
                            if len(found) >= limit:
                                return found[:limit]
    except Exception:
        pass

    # 2. Reliable seeded image URLs fallback so 3 images always load
    seed_base = urllib.parse.quote(clean_q.replace(" ", "-"))
    idx = 1
    while len(found) < limit and idx <= 10:
        candidate = f"https://picsum.photos/seed/{seed_base}-{len(excluded) + idx}/600/400"
        if candidate not in excluded and candidate not in found:
            found.append(candidate)
        idx += 1

    return found[:limit]