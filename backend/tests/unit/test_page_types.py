from geo.evaluation.page_types import classify


def test_classify_real_titles():
    cases = {
        "北京性价比专业录音棚推荐，外地的朋友也可-大众点评": "ranking",
        "北京KLE Music•博雅音乐录音棚，设备配置清单": "other",  # “清单”不是合集
        "录音棚一小时收费标准解析": "price",
        "第一次进录音棚，这几点别搞错": "guide",
        "教你如何选择录音棚才能不踩坑#鞍山录音棚": "guide",
        "一小时歌手体验：录音棚录歌全记录！-大众点评": "experience",
        "北京八零八二音频科技有限公司_百度百科": "profile",
        "北京和声鸣艺文化传播有限公司 - 爱企查": "profile",
        "北京中医医院顺义医院高压配电室运维外包服务项目中标公告": "news",
        "北京市噪声污染防治条例-快懂百科": "policy",
    }
    for t, want in cases.items():
        assert classify(t) == want, (t, classify(t))
    assert classify("soundfirm", "baike.baidu.com") == "profile"  # 标题看不出时按域名
