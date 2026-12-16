from types import SimpleNamespace

from geo.queries.families import group_questions


class GW:
    def __init__(self, content):
        self.c = content

    def chat(self, *a, **k):
        return SimpleNamespace(content=self.c)


def test_valid_partition_accepted():
    assert group_questions(GW('{"groups": [[0, 2], [1]]}'), ["a", "b", "c"]) == [[0, 2], [1]]


def test_non_partition_rejected_no_guessing():
    assert group_questions(GW('{"groups": [[0, 1]]}'), ["a", "b", "c"]) is None  # 缺题
    assert group_questions(GW('{"groups": [[0, 1], [1, 2]]}'), ["a", "b", "c"]) is None  # 重复
    assert group_questions(GW("不是 JSON"), ["a"]) is None
