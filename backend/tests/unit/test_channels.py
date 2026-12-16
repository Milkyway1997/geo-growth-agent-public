from geo.channels.registry import business_type, channel_of, weight


class Sub:
    def __init__(self, name, profile=None):
        self.name, self.profile = name, profile or {}


def test_domain_mapping_longest_suffix():
    assert channel_of("m.dianping.com") == "dianping"
    assert channel_of("www.douyin.com") == "douyin"
    assert channel_of("baike.baidu.com") == "baike"
    assert channel_of("map.baidu.com") == "baidu_map"  # 比 baidu.com 更长的后缀优先
    assert channel_of("aiqicha.baidu.com") == "corpinfo"
    assert channel_of("example.org") is None


def test_business_type_guess_and_override():
    assert business_type(Sub("云弦谷音乐工作室")) == ("local_consumer", "guessed")
    assert business_type(Sub("北京样本甲电气安装有限公司")) == ("b2b_service", "guessed")
    assert business_type(Sub("x", {"business_type": "online_retail"})) == ("online_retail", "set")


def test_weights_differ_by_type():
    assert weight("dianping", "local_consumer") > weight("dianping", "b2b_service")
    assert weight("corpinfo", "b2b_service") > weight("corpinfo", "local_consumer")
