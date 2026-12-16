"""官网读取：不同链接重定向到同一最终页时只处理一次（避免重复事实与重复模型调用）。"""

import httpx

from geo.knowledge.site_reader import read_site

ROOT_HTML = '<html><title>root</title><body><a href="/a">a</a><a href="/b">b</a></body></html>'
SAME_HTML = "<html><title>same</title><body>同一最终页内容</body></html>"


def _handler(req: httpx.Request) -> httpx.Response:
    if req.url.path == "/":
        return httpx.Response(200, headers={"content-type": "text/html"}, text=ROOT_HTML)
    if req.url.path in ("/a", "/b"):
        return httpx.Response(302, headers={"location": "/same"})
    if req.url.path == "/same":
        return httpx.Response(200, headers={"content-type": "text/html"}, text=SAME_HTML)
    return httpx.Response(404)


def test_redirect_to_same_final_url_is_read_once():
    client = httpx.Client(transport=httpx.MockTransport(_handler), follow_redirects=True)
    pages = read_site("https://x.com/", max_pages=10, client=client)
    urls = [p.url for p in pages]
    assert urls.count("https://x.com/same") == 1  # 只处理一次
    assert len(pages) == 2  # 根页 + 同一最终页
