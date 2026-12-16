from pathlib import Path

from geo.platforms.qwen_web.parse import parse_sources

FIX = Path(__file__).parent / "qwen_web" / "drawer_sources.txt"


def test_synthetic_drawer_sample_parsed_completely():
    items, total = parse_sources(FIX.read_text(encoding="utf-8"))
    assert total == 16 and len(items) == 16
    assert [i["rank"] for i in items] == list(range(1, 17))
    assert items[0]["domain"] == "m.dianping.com" and items[10]["domain"] == "baike.baidu.com"
    assert all(i["kind"] == "displayed_citation" for i in items)


def test_missing_entry_exposed_by_count_mismatch():
    text = "参考来源（3）\n1标题一\n官方知识库 a.com\n3标题三\n官方知识库 c.com\n"
    items, total = parse_sources(text)
    assert total == 3 and len(items) == 2  # 调用方据此标 citations_complete=False


def test_no_header_returns_none_total():
    assert parse_sources("") == ([], None)


def test_real_mac_drawers_long_site_names_ports_and_digit_titles():
    """Mac 第 2 轮任务 C 的真实抽屉：站点名长/含空格、域名带端口、标题以数字开头。"""
    text = (
        "参考来源（6）\n1707 Studio | 专业全链路音频工作室\n707studio.cn 707studio.cn\n"
        "2026年11月29日 - 摘要\n"
        "2‘This isn’t about limiting fan creativity.\nMusic Business Worldwide www.musicbusinessworldwide.com\n"
        "3PhonicMind: Pricing | Software Finder\nsoftwarefinder.com softwarefinder.com\n"
        "42026年北京声乐培训与录音一站式机构\n大众艺术网 www.dzysw.com.cn\n"
        "5英国音乐专业研究生留学作品集\n中国教育在线 www.eol.cn:10443\n2026年05月28日 - 2、现场面试优势\n"
        "6Audio Jam - AI for musicians\nAudio Jam audiojam.cn\n"
    )
    items, total = parse_sources(text)
    assert total == 6 and [i["rank"] for i in items] == [1, 2, 3, 4, 5, 6]
    assert items[0]["title"].startswith("707 Studio") and items[3]["title"].startswith("2026年")
    assert [i["domain"] for i in items][1:5] == [
        "www.musicbusinessworldwide.com",
        "softwarefinder.com",
        "www.dzysw.com.cn",
        "www.eol.cn",
    ]


def test_merge_scrolled_chunks_dedupes_by_rank():
    from geo.platforms.qwen_web.parse import merge_sources

    a = "参考来源（4）\n1甲\n百度百科 baike.baidu.com\n2乙\n抖音 www.douyin.com\n"
    b = "2乙\n抖音 www.douyin.com\n3丙\n知乎 www.zhihu.com\n4丁\n搜狐 www.sohu.com\n"
    items, total = merge_sources([a, b])
    assert total == 4 and [i["rank"] for i in items] == [1, 2, 3, 4]


def test_merge_chunk_starting_mid_list():
    from geo.platforms.qwen_web.parse import merge_sources

    a = "参考来源（10）\n" + "".join(f"{r}标题{r}\n抖音 www.douyin.com\n" for r in range(1, 8))
    b = "".join(f"{r}标题{r}\n知乎 www.zhihu.com\n" for r in range(6, 11))
    items, total = merge_sources([a, b])
    assert total == 10 and [i["rank"] for i in items] == list(range(1, 11))
