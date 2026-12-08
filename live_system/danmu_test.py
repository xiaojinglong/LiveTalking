# danmu_test.py — 弹幕自动回复闭环测试
# 前提: LiveTalking 已以 rtcpush 模式运行(会话自动创建, sessionid=0)
# 用法:
#   python danmu_test.py          # 交互模式: 终端输入一条弹幕, 数字人回复
#   python danmu_test.py --demo   # 自动模式: 连续发7条模拟弹幕(含重复条验证护栏)
import sys, time, json, urllib.request

API = 'http://127.0.0.1:8010/human'
SESSION_ID = '0'   # rtcpush 模式下服务启动时自动创建的会话

# 商品知识表 —— 生产环境换成你 Shopee 商品 API 的真实数据
PRODUCT = {
    'name': '星曜 X90 Pro',
    'price': '1299 元，今天直播间下单立减 100，到手价 1199 元',
    'promo': '今天直播间专属立减 100 元，下单还送原装保护壳',
    'colors': '星空蓝、曜石黑、珍珠白三个颜色',
    'shipping': '今天下午 4 点前下单当天发货，全国包邮',
    'warranty': '一年质保，支持七天无理由退换',
}

# 规则库: 命中关键词 -> 直接读知识表回答(不让大模型编造价格/优惠)
RULES = [
    (['多少钱', '价格', '贵不贵', '多少元'], lambda c: f"这款{PRODUCT['name']}现在{PRODUCT['price']}。"),
    (['优惠', '便宜', '打折', '券'], lambda c: f"{PRODUCT['promo']}。"),
    (['颜色', '配色', '什么色'], lambda c: f"有{PRODUCT['colors']}，都是现货。"),
    (['发货', '物流', '几天到', '快递'], lambda c: f"{PRODUCT['shipping']}。"),
    (['保修', '质保', '退换', '售后'], lambda c: f"{PRODUCT['warranty']}，放心购买。"),
    (['在吗', '主播', '真的吗'], lambda c: "在的，有任何问题都可以打在公屏上，我看到就回复。"),
]
FALLBACK = "这个问题我请客服帮你确认一下，稍后为你详细解答。"  # 答不了就转人工，不瞎编


def answer(comment: str) -> str:
    for kws, gen in RULES:
        if any(k in comment for k in kws):
            return gen(comment)
    return FALLBACK


_last = {}

def cooldown(comment: str) -> bool:
    """护栏: 60 秒内相同弹幕不重复回答"""
    now = time.time()
    if now - _last.get(comment, 0) < 60:
        return False
    _last[comment] = now
    return True


def speak(text: str, interrupt: bool = True):
    """把回答发给数字人播报"""
    req = urllib.request.Request(API, data=json.dumps({
        'sessionid': SESSION_ID, 'text': text, 'type': 'echo',
        'interrupt': interrupt}).encode(),
        headers={'Content-Type': 'application/json'})
    urllib.request.urlopen(req).read()


def demo():
    comments = ['主播这个多少钱', '有什么优惠吗', '都有什么颜色',
                '多久能发货', '能保修吗', '主播这个多少钱',  # 最后一条重复, 验证去重护栏
                '这个手机适合玩游戏吗']                        # 知识库外, 验证转人工
    for c in comments:
        print(f'弹幕: {c}')
        if not cooldown(c):
            print('  -> [护栏] 60秒内重复弹幕，跳过\n')
            continue
        a = answer(c)
        print(f'  -> 回复: {a}')
        speak(a)
        time.sleep(12)  # 等数字人说完这句再处理下一条
        print()


def interactive():
    print('输入弹幕回车发送 (exit 退出):')
    while True:
        c = input('弹幕> ').strip()
        if not c:
            continue
        if c in ('exit', 'quit'):
            break
        if not cooldown(c):
            print('  -> [护栏] 60秒内重复弹幕，跳过')
            continue
        a = answer(c)
        print(f'  -> 回复: {a}')
        speak(a)


if __name__ == '__main__':
    if '--demo' in sys.argv:
        demo()
    else:
        interactive()
