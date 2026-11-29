"""(29 Nov) A Persian search goes to SearXNG first; Serper only when SearXNG has under 3 Iranian shop pages."""
from types import SimpleNamespace

from crawler.fetch import Fetcher


class FakeSession:
    def __init__(self, results):
        self.results, self.posts, self.headers = results, 0, {"User-Agent": "t"}

    def get(self, url, params=None, timeout=0):
        return SimpleNamespace(status_code=200, json=lambda: {"results": self.results})

    def post(self, url, json=None, headers=None, timeout=0):
        self.posts += 1
        return SimpleNamespace(status_code=200, json=lambda: {"organic": [{"link": "https://x.ir/p"}]}, text="")


def make(tmp_path, results):
    f = Fetcher.__new__(Fetcher)
    f._cfg = {"search": {"searxng": "http://sx:8080"}, "_data_dir": tmp_path}
    f.cache_dir, f.cache_days, f.timeout = tmp_path / "c", 1, 5
    f.s = FakeSession(results)
    return f


def test_free_answer_used(tmp_path):
    res = [{"url": f"https://shop{i}.ir/product/{i}", "title": "t"} for i in range(4)]
    f = make(tmp_path, res)
    d = f.post_json("https://google.serper.dev/search", {"q": "شیر توپی", "gl": "ir", "hl": "fa", "num": 10}, {})
    assert d["source"] == "searxng" and len(d["json"]["organic"]) == 4 and f.s.posts == 0


def test_weak_answer_goes_to_serper(tmp_path):
    f = make(tmp_path, [{"url": "https://news.com/a"}, {"url": "https://shop.ir/p"}])
    d = f.post_json("https://google.serper.dev/search", {"q": "شیر توپی", "gl": "ir", "hl": "fa", "num": 10}, {})
    assert f.s.posts == 1 and "source" not in d


def test_site_query_not_free(tmp_path):
    res = [{"url": f"https://shop{i}.ir/p"} for i in range(5)]
    f = make(tmp_path, res)
    f.post_json("https://google.serper.dev/search", {"q": "site:a.ir شیر", "gl": "ir", "num": 10}, {})
    assert f.s.posts == 1
