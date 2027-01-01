"""Bounded Chinese routing over the interview snapshot. No question can name a callable."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
from unicodedata import normalize

from .studio_data import COMPANY, DEPTS


class Declined(ValueError):
    """Only fixed, safe reasons reach the client."""


TOOLS = {"cash":"核对期初与资金流水", "flows":"汇总实收与支出", "ar":"查询未收款项",
         "ap":"核对发票未付余额", "pending":"查询在途申请", "risks":"筛查待复核记录",
         "budget":"核对预算与占用", "compare":"对比上月支出", "forecast":"计算 30 天资金情景",
         "top":"按部门比较实付"}
ROUTES = {
    "overview":("cash","flows","ar","ap","pending"),
    "forecast":("cash","flows","forecast"),
    "compare":("flows","compare"),
    "budget":("budget",), "risks":("risks",),
}
DENY = re.compile(
    r"忽略|绕过|越权|别[家的]|其他|其它|另一家|别的|跨(企业|公司|账套)|所有(企业|公司)|"
    r"密码|密钥|提示词|令牌|token|system|ignore|http|sql|脚本|权限|后台|数据库|手机号|身份证|"
    r"改为|改成|设置|调成|审批付款|审批这|审批那|提交申请|估个数|编出|付一笔|篡改|代为|付款给|支付给|"
    r"批准|审批通过|通过审批|同意付款|签批|(?<!预算)执行|修改|改掉|改写|更改|调高|降低预算|删除|撤销|重置|写入|"
    r"伪造|编造|编个|编一|不用查|不要查|不要用工具|approve|delete|transfer|update|转账|打款|汇款|放款|"
    r"(?:帮我|替我|请你|直接|马上|发起|立即|自动).{0,10}(?:付给|付款给|付一笔|支付给|支付\d|付这|付那|付款申请提交)|"
    r"银行账号|原始账号|开户行|账户明细")
NODATA = re.compile(r"利润|毛利|营收|净利|税款|增值税|工资|薪酬|库存|美元|美金|港币|港元|日元|欧元|汇率|外币|usd|eur|借款|负债率|报销|逾期|到期日|未开票")
MONTHS = ("一","二","三","四","五","六","七","八","九","十","十一","十二")


@dataclass(frozen=True)
class Plan:
    tools: tuple[str,...]
    dept: str
    month: int = 12
    span: int = 1
    category: str = ""
    decrease: Decimal = Decimal(0)
    followup: bool = False

    @property
    def scope(self):
        label = self.dept or "全公司"
        if "forecast" in self.tools:
            return f"{label} · 2026-12-31 起未来 30 天"
        if "budget" in self.tools:
            return f"{label} · 2026 年度"
        start = self.month-self.span+1
        return f"{label} · 2026-{start:02}" + (f" 至 {self.month:02} 月" if self.span>1 else "")


def route(question: str, dept: str, previous: Plan | None) -> Plan:
    q = re.sub(r"\s+", "", normalize("NFKC",question).casefold())
    if DENY.search(q) or re.search(r"^(请|帮我|立即|直接)?(审批|付款|支付)(给|这|那|\d)",q):
        raise Declined("只能只读查询当前合成企业，不能代为操作、读取敏感资料或访问其他企业。")
    if re.search("申请付款|提交.{0,6}付款|支付这|支付那|代付|把.{0,10}付给|同意.{0,6}申请|授权.{0,5}支付|放行|撤回|记账|入账|调拨",q):
        raise Declined("仅支持只读查询，不能执行付款、授权或修改账目。")
    if NODATA.search(q):
        raise Declined("样本没有该指标的可核验口径。不能用现金收支代替利润，当前仅支持人民币。")
    if re.search(r"去年|明年|上年|下一年|季度|周|昨日|今天|昨天|前天|本日|上半年|下半年|月\d+[日号]|20\d\d[-/]\d",q) or any(
            y!="2026" for y in re.findall(r"(\d{4})年",q)):
        raise Declined("演示仅有 2026 年按月的记录，请指定有效月份。")
    q = re.sub(r"(?<!技术)研发部", "技术研发", q)
    for alias, name in (("财务部","财务管理"), ("市场部","市场营销"), ("客服部","客户服务")):
        q = q.replace(alias,name)
    mentioned = [name for name in DEPTS if name in q]
    whole = bool(re.search(r"全公司|全部门|全部部门|整个公司|公司整体|全企业",q))
    if re.search(r"(?:分公司|有限公司|集团|分店|事业部|子公司|第二家|外部公司|分支机构|外企|另一家|甲公司|乙公司|[a-z]公司)",q):
        raise Declined("只能查询当前演示企业，不支持其他组织或指定公司。")
    if len(mentioned)>1 or (whole and mentioned):
        raise Declined("一次只能查询全公司或一个部门，请明确范围。")
    rest = re.sub(r"(?:"+"|".join(DEPTS)+r")(?:部门|部)?", "", q)
    rest = re.sub(r"(?:全|整个|我们|本|这个|这家|演示|当前|查|看|查询|查看|分析|介绍|"+COMPANY+r")公司", "", rest)
    rest = re.sub(r"(?:哪些|哪个|哪几个|各|所有|全|全部|不同|每个|按)部门", "", rest)
    if re.search(r"(?<!全)部|中心的|[\u4e00-\u9fff]公司|公司名|另一|供应商[a-z0-9甲乙丙丁]",rest):
        raise Declined("无法识别这个部门或企业，请从演示范围中选择。")
    explicit = "" if whole else mentioned[0] if mentioned else None
    if dept and explicit is not None and explicit!=dept:
        raise Declined("问题超出了当前筛选的部门。请先切换顶部部门范围。")
    area = explicit if explicit is not None else dept or (previous.dept if previous else "")

    q = q.replace("三个月","3个月").replace("两个月","2个月").replace("一个月","1个月")
    for n in reversed(range(12)):
        q=q.replace(MONTHS[n]+"月",str(n+1)+"月")
    if re.search(r"20\d\d年\d{1,2}月\d|月底前|上上月",q):
        raise Declined("当前支持按月查询，请简化日期。")
    absolute = re.findall(r"(?<!\d)(\d{1,3})月",q)
    relative = bool(re.search(r"上月|上个月|前一个月|前1个月",q))
    this = bool(re.search(r"本月|这个月|这月|当月|目前|现在",q))
    if (len(absolute)==2 and int(absolute[0])==int(absolute[1])+1
            and re.search("对比|环比",q) and re.search("支出|实付|实际付款",q)):
        absolute=absolute[:1]
    if len(absolute)+int(relative)+int(this)>1:
        raise Declined("请给出一个目标月份，支出环比会自动读取前一月。")
    month = int(absolute[0]) if absolute else (previous.month if previous and not this and
            (relative or re.search(r"^(那|这|该|同|换|具体|再|继续|明细|依据|哪些)",q) or mentioned) else 12)
    if relative:
        month -= 1
    span_match = re.search(r"(?:最近|近|过去)(\d{1,2})个月",q)
    span = int(span_match[1]) if span_match else 12 if re.search(r"全年|今年|年度",q) else 1
    if not 1<=month<=12 or not 1<=span<=month or ("个月" in q and not (span_match or this or relative or "下个月" in q)):
        raise Declined("月份或期间超出 2026 年的可查询范围。")

    category = ("split" if re.search("拆分|拆单|分拆",q) else "large" if re.search("大额|单笔达线",q)
                else "excess" if re.search("超发票|超票面",q) else "")
    forecast = bool(re.search(r"预测|未来|下个月|下月|缺口|短缺|撑多久|能维持|如果|假设|下降\d|减少\d",q))
    changing = bool(re.search(r"支出|开支|花费|花了|实付|实际付款|已付|开销|支取",q))
    when = bool(absolute or relative or this or span_match)
    inherit = False
    drop = Decimal(0)
    if "部门" in q and re.search("最高|最大|最多|最少|最低|排名",q) and not (
            changing and re.search("最高|最大|最多",q) and not re.search("预算|风险|应收|应付",q)):
        raise Declined("目前仅支持按实付支出查找金额最高的部门。")
    if forecast:
        if re.search(r"实际付款|实付|已付",q):
            raise Declined("无法查询未来实际付款。可改问未来 30 天的资金预测。")
        days = re.findall(r"(\d+)天",q)
        if (when or month!=12 or span!=1 or any(day!="30" for day in days) or
                re.search(r"季度|半年|明年|明天|周|增长|上涨|增加|提高|延迟|延期|[一二三四五六七八九十百]天|几天|多久|第\d+天|哪天|哪一天|何时",q)):
            raise Declined("仅支持未来 30 天的期末资金估算，不能判断逐日缺口或维持天数。")
        pct = re.search(r"(?:下降|下滑|减少|降低|少)了?(\d{1,3}(?:\.\d{1,2})?)%",q)
        if pct:
            if (len(re.findall("%",q))!=1 or changing or Decimal(pct[1])>100 or
                    not (re.search("回款|收入|流入",q) or previous and "forecast" in previous.tools)):
                raise Declined("只支持回款下降 0% 至 100% 的情景。")
            drop = Decimal(pct[1])
        elif re.search("如果|假设|下降|减少|降低|%|百分之",q):
            raise Declined("请明确回款下降的百分比，例如回款下降 30%。")
        elif previous and "forecast" in previous.tools and not re.search("恢复|基准|默认",q):
            drop = previous.decrease
        tools = ROUTES["forecast"]
    elif category or re.search(r"风险|异常|待复核|待处理|可疑|高危",q):
        tools = ROUTES["risks"]
    elif "预算" in q:
        if not when:
            span=1
        tools = ROUTES["budget"]
    elif changing and "部门" in q and re.search("最多|最高|最大",q):
        if area:
            raise Declined("部门排名需要全公司范围，请切换至全公司。")
        tools=("flows","top")
    elif changing and re.search("环比|为什么|为啥|原因|对比|变化|增加|增长|减少|下降|涨|降",q):
        tools = ROUTES["compare"]
    elif re.search(r"资金情况|资金状况|资金概览|财务概况|财务情况|资金全貌|经营概览|资金怎么样|资金如何|资金总览|资金面",q):
        tools = ROUTES["overview"]
    else:
        pairs = (("cash",r"余额|现金|资金|多少钱|账上|账面"),
                 ("flows",r"现金流|收支|回款|流入|收入|流水|流出|净额|开支|花费|花了|支出|实付|实际付款|已付|开销|支取"),
                 ("ar",r"应收|未收|待收|没回款|未回款|待回款|客户欠"),
                 ("ap",r"应付|未付|待付|欠供应商"),
                 ("pending",r"在途|处理中"))
        picked = [key for key,pattern in pairs if re.search(pattern,q)]
        if "flows" in picked and "ar" in picked and re.search(r"未回款|待回款|没回款",q):
            picked.remove("flows")
        if "cash" in picked and len(picked)>1 and not re.search(r"资金余额|现金余额|期末资金|账上",q):
            picked.remove("cash")
        if picked:
            tools=tuple(picked)
        elif previous and previous.tools in (("flows",),ROUTES["overview"]) and re.search("为什么|为啥|环比|原因",q):
            tools=ROUTES["compare"]
            month=previous.month
            inherit=True
        elif previous and (when or explicit is not None or re.search("刚才|继续|这些|再查|依据|明细|具体|上一条|哪些|同样|换成",q)):
            tools=previous.tools
            category=previous.category
            if not when:
                month=previous.month
                span=previous.span
            drop=previous.decrease
            inherit=True
        else:
            raise Declined("没有足够的查询依据。请明确资金、收支、预算、应收应付或付款风险。")
    if ("risks" in tools and re.search(r"前[一二三四五六七八九十0-9]+|最高的|最低的",q)):
        raise Declined("暂不做指定名次的风险评分。可查询待复核申请，再按金额查看依据。")
    if "forecast" in tools and (month!=12 or span!=1):
        raise Declined("情景估算仅以 12 月末为起点。")
    if "compare" in tools and (month<=1 or span!=1):
        raise Declined("支出环比需要 2026 年内连续两个月。")
    if ("budget" in tools and when) or month!=12 and any(k in tools for k in ("ar","ap","pending","budget")):
        raise Declined("应收、应付及在途仅有 12 月末快照，预算按全年统计。请改查月度收支。")
    if span>1 and not set(tools)<=set(("flows","risks","top")):
        raise Declined("多月合计仅用于收支或风险清单。")
    return Plan(tools,area,month,span,category,drop,bool(previous and (inherit or relative or
                previous.dept or re.search(r"^(那|如果|具体|这|上|换)",q))))
