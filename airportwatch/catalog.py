# airportwatch catalog —— 机场（代理服务）监测名录
#
# 数据来源：用户 2026-11-30 对 X（Twitter）上机场讨论的梳理。
# 关键结论（写进监测逻辑与页面提示，不写进任何推荐）：
#   - X 上没有靠谱的「机场排行」。点赞最高的几条，是同一份带邀请链接的
#     名单在互相转发，热度不等于还能用；不要按赞数买。
#   - 不要年付，也不要押一家。只用月付或按量，金额控制在跑路也无所谓；
#     至少两个来源，一个挂了还有备用。
#   - 便宜机场和干净 IP 是两件事。刷信息用共享节点；账号、支付、AI
#     不要走万人骑的出口。要固定、干净的地址，更多是转到自己的 VPS。
#   - 免费节点、来路不明的客户端不要碰。大陆使用未经批准的跨境信道有
#     合规风险，共享节点也会看到你的流量。
#   - 域名经常换，在售状态是假的，X 上的「推荐」大部分是返佣。
#     所以这里不放任何邀请/返佣链接，buy 只写官网首页（无参数）。
#
# 域名核实（2026-11-30）：13 家国产机场的域名经谷歌搜索 + 实测抓取核实。
#   实测方法：TCP 443 握手 + HTTPS 首页抓取，核对返回标题是否为该机场官网。
#   11 家已核实填入；2 家未找到可靠域名（薄荷云、极速），host 仍为空，
#   不要把同名 IDC 公司或 2023 年返佣帖里的域名填进去。
#   实测环境是境外云主机（经出口代理），延迟/IP 仅供参考；真正有意义的是
#   境内 Globalping 延迟（probe.py 会测）。域名仍可能再换，有效期按周算。
# DlerCloud（墙洞）2026-02 已确认死亡（洞主被抓、节点基本离线），
# 因无可核实的域名，不列入名录，仅作反例写在 README 里。
#
# monthly_cny：月付折算价（人民币/月），按量套餐与未核实的写 None，
# plan 里写文字说明。全站价格统一人民币：commercial 组原价为美元/欧元，
# 按 2026-11-30 汇率（USD/CNY 6.654、EUR/CNY 7.2632）折算，原价写在 note。
# traffic：套餐流量；login：public=官网公开价 / login=需登录看价 /
# partial=起价公开、明细需登录 / nodomain=无可靠域名。

CATALOG = [
    # ---- 高赞名单（11 月“亲测名单”，约 8600 赞、6800 收藏；几天后又被原样转了一遍约 4100 赞）----
    {"id": "saiboyun", "name": "赛博云", "tier": "hot", "host": "app.saibocloud.org",
     "buy": "https://app.saibocloud.org/", "plan": "不限时按量 · 100GB", "monthly_cny": None, "price_text": "¥8/100GB",
     "traffic": "100GB（不限时）", "login": "login",
     "tags": "高赞名单", "risk": "未核实",
     "note": "11 月高赞“亲测名单”成员；测过不代表一直稳，别只靠一家。域名已核实 2026-11-30（HTTP 200，标题“赛博云”）；主站 saiboyun.org 在大陆被墙，这里用大陆可直连的 app.saibocloud.org；发布页 saiboyun.pages.dev。套餐 2026-11-30 登录核实共 14 档：不限时按量 100G ¥8、500G ¥38、1000G ¥68、2000G ¥128、5000G ¥298（设备不限）；包月 ¥3/120GB 起至 ¥168/12500GB（续费同价，设备 3–30 台，年付更便宜）"},
    {"id": "ikuuu", "name": "iKuuu", "tier": "hot", "host": "ikuuu.foo",
     "buy": "https://ikuuu.foo/", "plan": "付费档 · 300GB/30天", "monthly_cny": 12,
     "traffic": "300GB/30天", "login": "login",
     "tags": "高赞名单,老牌", "risk": "老牌≠不跑路",
     "note": "被两份高赞名单都点名；活得久只说明比三个月的新站久，不是不跑路。域名已核实 2026-11-30（标题“iKuuuVPN最新域名”），但站点本身不稳定（两次实测一次 200、一次超时）；备用 ikuuu.bar，查询页 ikuuu.ltd"},
    {"id": "airtcp", "name": "AirTCP", "tier": "hot", "host": "airtcp.com",
     "buy": "https://airtcp.com/", "plan": "入门包月 · 100GB/30天", "monthly_cny": 15.8,
     "traffic": "100GB/30天", "login": "public",
     "tags": "高赞名单", "risk": "未核实",
     "note": "11 月高赞“亲测名单”成员；测过不代表一直稳。域名已核实 2026-11-30（HTTP 200，标题“AirTCP”）；域名换过多次（airtcp.cc、airtcp8.com），仍可能再换"},
    {"id": "xeno", "name": "Xeno", "tier": "hot", "host": "xenolink.net",
     "buy": "https://xenolink.net/", "plan": "未公开（需登录）", "monthly_cny": None,
     "traffic": "未公开", "login": "login",
     "tags": "高赞名单", "risk": "未核实",
     "note": "11 月高赞“亲测名单”成员；界面、一次性买断被提及。域名已核实 2026-11-30（HTTP 200，标题“Xeno Link”）；控制台 console.xenolink.net"},
    {"id": "mojie", "name": "魔戒", "tier": "hot", "host": "mojie.app",
     "buy": "https://mojie.app/", "plan": "不限时流量包 · 130GB", "monthly_cny": None, "price_text": "¥19.9/130GB",
     "traffic": "130GB（不限时）", "login": "login",
     "tags": "高赞名单,按量", "risk": "本周全是联盟推广",
     "note": "不限时流量包 130GB ¥19.9 起（第三方 GitHub 机场百科 2026-09-15 记录，官网需登录未能复核）；不要年付。域名已核实 2026-11-30（HTTP 200，标题“登录 - 魔戒.net”）；并行域名 mojie.co、mojie.host，经常轮换"},
    {"id": "nxonearth", "name": "NxonEarth", "tier": "hot", "host": "nxonearth.com",
     "buy": "https://nxonearth.com/", "plan": "未公开（需登录）", "monthly_cny": None,
     "traffic": "未公开", "login": "login",
     "tags": "高赞名单", "risk": "未核实",
     "note": "11 月高赞“亲测名单”成员；测过不代表一直稳。域名已核实 2026-11-30（Cloudflare 403 挑战页，站点真实存在）；原 Nexitally（奶昔）新主站，备用入口 naiixi.com。套餐 2026-11-30 未能核查：官网 Cloudflare 验证未通过"},
    # ---- 个人印象帖（几百赞；账号简介里多半就在推自家链接）----
    {"id": "liangxinyun", "name": "良心云", "tier": "impression", "host": "良心云.cc",
     "buy": "https://良心云.cc/", "plan": "未公开（需登录）", "monthly_cny": None,
     "traffic": "未公开", "login": "login",
     "tags": "个人印象", "risk": "未核实",
     "note": "个人印象帖（几百赞）；推文账号多半在推自家链接。域名已核实 2026-11-30（Cloudflare 403 挑战页，站点真实存在）；主站 良心云.com 国内常打不开，这里用可直连的 良心云.cc；.top/.xyz/.vip/.net 是冒名站，不要用。套餐 2026-11-30 未能核查：官网 Cloudflare 验证未通过"},
    {"id": "duoduoyun", "name": "朵朵云", "tier": "impression", "host": "ddjs.store",
     "buy": "https://ddjs.store/", "plan": "未公开（需登录）", "monthly_cny": None,
     "traffic": "未公开", "login": "login",
     "tags": "个人印象", "risk": "未核实",
     "note": "个人印象帖（几百赞）；推文账号多半在推自家链接。域名已核实 2026-11-30（HTTP 200，标题“朵朵云加速官网”）；ddjs.online 为后台标注的官网地址；不要和“多多云”（ddyun.org）混淆。套餐 2026-11-30 核查时官网无响应，未公开"},
    {"id": "yuetong", "name": "悦通", "tier": "impression", "host": "yue.to",
     "buy": "https://yue.to/", "plan": "月付起价（流量未公开）", "monthly_cny": 7,
     "traffic": "未公开", "login": "partial",
     "tags": "个人印象,家宽", "risk": "贵",
     "note": "被提为家宽、AI 纯净方向；贵，而且共享家宽一样会被打上标签。域名已核实 2026-11-30（HTTP 200，标题“悦通 YueLink”）；控制台 my.yue.to，状态页 status.yue.to。套餐 2026-11-30 核官网：首页称 7 元/月起，套餐明细需登录"},
    {"id": "boheyun", "name": "薄荷云", "tier": "impression", "host": "",
     "buy": "", "plan": "未公开（需登录）", "monthly_cny": None,
     "traffic": "未公开", "login": "nodomain",
     "tags": "个人印象", "risk": "未核实",
     "note": "个人印象帖（几百赞）。域名未找到：搜索结果全是同名 IDC 公司 boheidc.cn（卖云服务器，与机场不是同一业务），不要填；机场侧只有一条 2023 年旧帖且无域名"},
    {"id": "sanmao", "name": "三毛", "tier": "impression", "host": "三毛导航.com",
     "buy": "https://三毛导航.com/", "plan": "不限时套餐 · 1000G", "monthly_cny": None, "price_text": "¥25.99/1000G",
     "traffic": "1000G（不限时）", "login": "login",
     "tags": "个人印象,便宜档", "risk": "未核实",
     "note": "被提为便宜档（刷 X、视频，一个月几块到二三十）。域名已核实 2026-11-30（HTTP 200，标题“三毛导航”）；海外主域 三毛机场.com 在大陆被墙，海外 2.0 站 smjc2.com。套餐为第三方登录后台核对（2026-10-12）：不限时 1000G ¥25.99，另有年付 ¥3 起"},
    {"id": "jisu", "name": "极速", "tier": "impression", "host": "",
     "buy": "", "plan": "未公开（需登录）", "monthly_cny": None,
     "traffic": "未公开", "login": "nodomain",
     "tags": "个人印象", "risk": "未核实",
     "note": "个人印象帖（几百赞）。域名未找到：搜到的“魅影极速”“速界机场”是另外两家；唯一叫“极速机场”的是一篇 2023 年返佣帖，域名极可能已换，不能采用"},
    {"id": "tianjiyun", "name": "天机云", "tier": "impression", "host": "tianjiyun.org",
     "buy": "https://tianjiyun.org/", "plan": "个人畅享 · 200GB/月", "monthly_cny": 19,
     "traffic": "200GB/月", "login": "public",
     "tags": "个人印象,家宽", "risk": "贵",
     "note": "被提为家宽、AI 纯净方向；贵，而且共享家宽一样会被打上标签。域名已核实 2026-11-30（HTTP 200，标题“天机云 TIANJI CLOUD”）；状态页 status.tianjiyun.org。套餐 2026-11-30 核官网价：个人畅享 ¥19/月 200GB，无长期流量包"},
    # ---- 老牌商业 VPN（清单帖求互动，不是实测；大陆直连是否还能用，评论区自己都对不上）----
    {"id": "nordvpn", "name": "NordVPN", "tier": "commercial", "host": "nordvpn.com",
     "buy": "https://nordvpn.com/", "plan": "Basic 月付 · 不限流量", "monthly_cny": 86.4, "price_text": "¥86.4/月",
     "traffic": "不限流量", "login": "public",
     "tags": "商业VPN", "risk": "大陆直连可用性未核实",
     "note": "清单帖求互动，非实测；主体在境外，付费纠纷有地方找，但协议和封锁是两回事。套餐 2026-11-30 核官网价（月付档，不限流量；原价 $12.99/月，按 2026-11-30 汇率折算人民币）"},
    {"id": "expressvpn", "name": "ExpressVPN", "tier": "commercial", "host": "expressvpn.com",
     "buy": "https://www.expressvpn.com/", "plan": "月付 · 不限流量", "monthly_cny": 86.2, "price_text": "¥86.2/月",
     "traffic": "不限流量", "login": "public",
     "tags": "商业VPN", "risk": "大陆直连可用性未核实",
     "note": "清单帖求互动，非实测；主体在境外，付费纠纷有地方找，但协议和封锁是两回事。套餐 2026-11-30 核官网价（月付档，不限流量；原价 $12.95/月，按 2026-11-30 汇率折算人民币）"},
    {"id": "protonvpn", "name": "Proton VPN", "tier": "commercial", "host": "protonvpn.com",
     "buy": "https://protonvpn.com/", "plan": "VPN Plus 月付 · 不限流量", "monthly_cny": 66.5, "price_text": "¥66.5/月",
     "traffic": "不限流量", "login": "public",
     "tags": "商业VPN", "risk": "大陆直连可用性未核实",
     "note": "清单帖求互动，非实测；主体在境外，付费纠纷有地方找，但协议和封锁是两回事。套餐 2026-11-30 核官网价（月付档，不限流量；原价 $9.99/月，按 2026-11-30 汇率折算人民币）"},
    {"id": "mullvad", "name": "Mullvad", "tier": "commercial", "host": "mullvad.net",
     "buy": "https://mullvad.net/", "plan": "月付 · 不限流量", "monthly_cny": 36.3, "price_text": "¥36.3/月",
     "traffic": "不限流量", "login": "public",
     "tags": "商业VPN", "risk": "大陆直连可用性未核实",
     "note": "清单帖求互动，非实测；主体在境外，付费纠纷有地方找，但协议和封锁是两回事。套餐 2026-11-30 核官网价（月付档，不限流量；原价 €5/月，按 2026-11-30 汇率折算人民币）"},
    {"id": "astrill", "name": "Astrill", "tier": "commercial", "host": "astrill.com",
     "buy": "https://www.astrill.com/", "plan": "月付 · 不限流量", "monthly_cny": 199.6, "price_text": "¥199.6/月",
     "traffic": "不限流量", "login": "public",
     "tags": "商业VPN", "risk": "大陆直连可用性未核实",
     "note": "清单帖求互动，非实测；主体在境外，付费纠纷有地方找，但协议和封锁是两回事。套餐 2026-11-30 核官网价（月付档，不限流量；原价 $30/月，按 2026-11-30 汇率折算人民币）"},
]
TIERS = [("hot", "高赞名单"), ("impression", "个人印象"), ("commercial", "商业 VPN")]
