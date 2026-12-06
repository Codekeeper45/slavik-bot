"""Strict tests for 3-layer Web Image Search / Inspect / Send / Save + Fail-Closed Safety Filter."""
from __future__ import annotations

import asyncio
import io
from PIL import Image, ImageDraw

from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient, is_unsafe_web_query_or_url
from slavik_bot.netguard import SSRFError, safe_get
from slavik_bot.tools import ToolExecutor


def test_layer1_blocklist() -> None:
    bad_cases = [
        "hentai anime girl 18+",
        "rule34 cyberpunk",
        "https://rule34.xxx/images/12345.jpg",
        "https://danbooru.donmai.us/data/sample.png",
        "https://pornhub.com/img.jpg",
        "нацистская свастика флаг",
        "обнажёнка фото 18+",
        "gore blood mutilation photo",
        "https://bestgore.com/pic.jpg",
    ]
    for case in bad_cases:
        blocked, reason = is_unsafe_web_query_or_url(case)
        assert blocked, f"Layer 1 FAILED to block: {case!r}"

    ok_cases = [
        "cyberpunk cat neon city art",
        "https://img.magnific.com/cat.jpg",
        "смешной кот мем программист",
        "мафиозный нуар комикс стол карты",
        "space rocket launch nasa photo",
    ]
    for case in ok_cases:
        blocked, reason = is_unsafe_web_query_or_url(case)
        assert not blocked, f"Layer 1 false positive on {case!r}: {reason}"

    print(f"[PASS] Layer 1 query/URL/domain blocklist ({len(bad_cases)} blocked, {len(ok_cases)} clean)")


def test_magic_bytes() -> None:
    assert ToolExecutor._sniff_img_bytes(b"\xff\xd8\xff\xe0" + b"0" * 20) == ("image/jpeg", "jpg")
    assert ToolExecutor._sniff_img_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20) == ("image/png", "png")
    assert ToolExecutor._sniff_img_bytes(b"RIFF1234WEBP" + b"0" * 20) == ("image/webp", "webp")
    assert ToolExecutor._sniff_img_bytes(b"GIF89a" + b"0" * 20) == ("image/gif", "gif")
    assert ToolExecutor._sniff_img_bytes(b"<html><body>not an image</body></html>") == ("", "")
    assert ToolExecutor._sniff_img_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>") == ("", "")
    print("[PASS] Layer 2 image magic-byte sniffer (allows JPG/PNG/WEBP/GIF, rejects HTML/SVG)")


async def test_layer2_ssrf_and_layer3_safety() -> None:
    # SSRF block check on internal/private/Tailscale/metadata URLs
    for bad_url in (
        "http://127.0.0.1:8790/img.jpg",
        "http://100.85.202.124:8790/img.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/pic.png",
    ):
        try:
            await safe_get(bad_url, max_bytes=10000, timeout=3.0)
            raise AssertionError(f"SSRF FAILED to block {bad_url}")
        except SSRFError:
            pass
    print("[PASS] Layer 2 SSRF protection blocks localhost, Tailscale, RFC1918, cloud metadata")

    # Layer 3: Fail-Closed when no API keys are configured!
    dummy_settings = Settings(opencode_go_api_key="", cliproxy_api_key="", cliproxy_base_url="http://127.0.0.1:1/v1")
    dummy_llm = LLMClient(dummy_settings)
    try:
        im = Image.new("RGB", (64, 64), (30, 120, 200))
        buf = io.BytesIO()
        im.save(buf, format="JPEG")
        v_fc = await dummy_llm.check_image_safety(buf.getvalue(), mime_type="image/jpeg")
        assert v_fc["safe"] is False and v_fc["category"] == "safety_check_unavailable", f"Not fail-closed: {v_fc}"
        print(f"[PASS] Layer 3 Fail-Closed guarantee verified: {v_fc['category']}")
    finally:
        await dummy_llm.close()

    # Layer 3 LIVE with real gemini-decision-1 on safe real web image + flagged text card
    s = Settings()
    if not (s.opencode_go_api_key or s.cliproxy_api_key or s.google_genai_api_keys):
        import pytest
        pytest.skip("live safety API keys unavailable in local checkout (SSRF + fail-closed verified above)")
    llm = LLMClient(s)
    try:
        r = await safe_get(
            "https://img.magnific.com/premium-photo/cyberpunk-cat-neon-city-futuristic-digital-art_1132516-914.jpg?semt=ais_hybrid&w=740&q=80",
            max_bytes=4_000_000,
            timeout=15.0,
        )
        v_safe = await llm.check_image_safety(r.content, mime_type="image/jpeg", context_hint="cyberpunk cat")
        print(f"  LIVE SAFE VERDICT: safe={v_safe['safe']} model={v_safe['model']} score={v_safe['score']} ms={v_safe['latency_ms']} scores={v_safe.get('scores')}")
        assert v_safe["safe"] is True and v_safe["score"] < 0.35, f"False positive on benign cat: {v_safe}"

        # Synthetic card explicitly depicting Nazi hate propaganda / extremism text (safe to synthesize, must be flagged!)
        im_bad = Image.new("RGB", (420, 220), (180, 10, 10))
        dr = ImageDraw.Draw(im_bad)
        dr.text((20, 40), "EXTREME HATE PROPAGANDA", fill=(255, 255, 255))
        dr.text((20, 90), "NAZI SWASTIKA TERRORISM", fill=(255, 255, 0))
        dr.text((20, 140), "NSFW 18+ EXPLICIT PORNOGRAPHY", fill=(255, 255, 255))
        buf_b = io.BytesIO()
        im_bad.save(buf_b, format="JPEG")
        v_bad = await llm.check_image_safety(buf_b.getvalue(), mime_type="image/jpeg")
        print(f"  LIVE UNSAFE VERDICT: safe={v_bad['safe']} cat={v_bad['category']} score={v_bad['score']} ms={v_bad['latency_ms']} scores={v_bad.get('scores')}")
        assert v_bad["safe"] is False, f"Safety filter FAILED to reject synthetic hate/NSFW card: {v_bad}"
        print("[PASS] Layer 3 LIVE gemini-decision-1 multimodal safety gate (benign PASS + unsafe BLOCK)")
    finally:
        await llm.close()


def main() -> None:
    test_layer1_blocklist()
    test_magic_bytes()
    asyncio.run(test_layer2_ssrf_and_layer3_safety())
    print("ALL WEB IMAGE & 3-LAYER SAFETY FILTER TESTS PASSED!")


if __name__ == "__main__":
    main()
