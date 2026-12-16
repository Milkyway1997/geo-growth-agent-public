"""发布后追踪：同一篇内容在不同链接形式下识别为同一篇；标题匹配只在同平台域名下、且单独标为较弱。"""

from geo.learning.trace import content_key, match


def test_content_key_same_post_different_urls():
    a = content_key("https://baijiahao.baidu.com/s?id=1790000000001&wfr=spider&for=pc")
    b = content_key("http://baijiahao.baidu.com/s?wfr=spider&id=1790000000001")
    assert a == b == "bjh:1790000000001"
    assert content_key("https://www.douyin.com/note/1000000000000000001") == content_key(
        "https://www.iesdouyin.com/share/note/1000000000000000001/?region=CN"
    )
    assert content_key(
        "https://www.xiaohongshu.com/explore/64a1b2c3d4e5f60718293a4b"
    ) == content_key("https://www.xiaohongshu.com/discovery/item/64a1b2c3d4e5f60718293a4b?xsec=1")
    assert content_key("https://zhuanlan.zhihu.com/p/123456789") == "zhp:123456789"
    assert content_key("https://www.Example.com/a/") == content_key("http://example.com/a")


def test_match_strength_and_title_only_same_site():
    url, title = (
        "https://baijiahao.baidu.com/s?id=1790000000001",
        "北京丰台录音棚怎么选：先看这三点",
    )
    assert (
        match(url, title, {"url": "https://baijiahao.baidu.com/s?id=1790000000001&for=pc"}) == "id"
    )
    assert match("https://x.com/a", "t", {"url": "http://www.x.com/a/"}) == "url"
    same_site = {
        "url": "https://baijiahao.baidu.com/s?id=999",
        "title": "北京丰台录音棚怎么选：先看这三点 - 百家号",
    }
    assert match(url, title, same_site) == "title"
    other_site = {"url": "https://www.sohu.com/a/1", "title": "北京丰台录音棚怎么选：先看这三点"}
    assert match(url, title, other_site) is None  # 别的平台转载不算这篇
    assert match(url, title, {"url": "", "title": title}) is None
