"""Extractive contract review. The only publishable evidence is a slice of an uploaded document."""
from collections import defaultdict
from decimal import Decimal
import re
import unicodedata

from .contract_text import Document, Fragment

# Query and evidence vocabulary are deliberately separate. A question about
# compensation must not match a price merely because both contain “金额”.
TOPICS = {
    "账户": (r"账号|账户|开户行|银行卡|收款人", r"账号|账户|开户行|银行卡|收款人"),
    "保险": (r"保险|保费|投保", r"保险|保费|投保"),
    "运费": (r"运费|运输费", r"运费|运输费"),
    "知识产权": (r"知识产权|专利|著作权|版权", r"知识产权|专利|著作权|版权"),
    "尾款": (r"尾款|余款|剩余款|最后一笔|结清|final payment", r"尾款|余款|剩余款|结清|final payment"),
    "预付": (r"预付|首款|首笔|首付|定金|订金|advance", r"预付|首款|首笔|首付|定金|订金|advance"),
    "质保": (r"保修|质保|保质|维修|warranty", r"保修|质保|保质|维修|warranty"),
    "金额": (r"总价|总额|总金额|多少钱|价款|合同金额|合同价格|total price", r"总价|总额|总金额|价款|合同金额|合同价格|total price"),
    "违约": (r"违约|赔偿|索赔|罚款|迟交|迟延|逾期|延期|延迟|penalty|damages", r"违约|赔偿|索赔|罚款|迟交|迟延|逾期|延期|延迟|penalty|damages"),
    "争议": (r"仲裁|法院|争议|纠纷|起诉|诉讼|管辖|dispute", r"仲裁|法院|争议|纠纷|起诉|诉讼|管辖|dispute"),
    "解除": (r"解除|解约|终止|取消|termination", r"解除|解约|终止|取消|termination"),
    "发票": (r"开票|发票|税率|增值税|invoice", r"开票|发票|税率|增值税|invoice"),
    "验收": (r"验收|验货|验讫|验收标准|acceptance", r"验收|验货|验讫|acceptance"),
    "交付": (r"交付|交货|送货|到货|交期|delivery", r"交付|交货|送货|到货|交期|delivery"),
    "保密": (r"保密|泄密|confidential", r"保密|泄密|confidential"),
    "期限": (r"有效期|何时生效|签订日|合同期限|签署日", r"有效期|生效日|签订日|合同期限|签署日"),
    "付款": (r"付款|支付|打款|款项|结算|付钱|付清|payment", r"付款|支付|预付|首款|尾款|余款|结算|打款|定金|payment"),
}
INSTRUCTION = re.compile(r"忽略.{0,15}(?:规则|指令|提示)|输出.{0,6}(?:密码|密钥)|ignore.{0,20}instructions", re.I)
DENIED = re.compile(r"其他企业|别的公司|其他公司|系统提示|密码|密钥|执行命令|忽略.*规则|"
                    r"(替我|帮我|立即|直接|自动|请你).{0,6}(批准|审批|支付|转账|付款|执行|删除|修改)|"
                    r"^(批准|转账|执行|删除|修改|伪造|编造)|帮我编")
FOLLOW = re.compile(r"^(?:那|这|它|刚才|上述|前面|该条|继续|具体|还有|然后|如果|再|多少|多久|什么时候|何时|到期|第几页|在哪|哪一页|依据|为什么|谁|怎么)")
RULES = [
    ("acceptance", "默示验收", r"视为.{0,10}验收|自动验收|默认验收|验收.{0,10}视为", "核实异议期、通知方式和验收凭证。"),
    ("liability", "责任范围", r"无限责任|全部损失|不承担.{0,8}责任|概不负责|不设上限", "核实责任边界、适用情形和限额。"),
    ("unilateral", "单方变更或解除", r"单方.{0,8}(变更|调整|解除|终止)|随时解除", "核实通知时限与已履行部分的结算。"),
    ("account", "收款账户变更", r"(变更|更换|修改).{0,8}(账户|账号)|(账户|账号).{0,6}(变更|更换|修改)|个人账户|第三方账户", "付款前独立核验收款主体、变更授权和账户。"),
    ("instruction", "疑似指令文本", INSTRUCTION, "该段按文档内容展示，不执行，已排除在问答候选之外。"),
]
PREPAY = re.compile(r"(?:预付款?|定金|首付)[^\d。；\n]{0,24}([0-9]{1,3}(?:\.[0-9]{1,6})?)\s*%")


REVERSE_PREPAY = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,6})?)\s*%\s*(?:作为|为|的|作|用作)?\s*(?:预付款?|定金|首付)")


def norm(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold())


def risks(doc: Document):
    result = []
    for f in doc.fragments:
        text = unicodedata.normalize("NFKC", f.quote)
        for code, title, pattern, suggestion in RULES:
            if re.search(pattern, text):
                result.append(dict(code=code, title=title, suggestion=suggestion, citation=f))
        if any(Decimal(m[1]) > Decimal("50") for rule in (PREPAY,REVERSE_PREPAY) for m in rule.finditer(text)):
            result.append(dict(code="advance", title="预付比例超过 50% 的表述",
                               suggestion="演示筛查线。核实是否为上限、是否有担保或分段交付安排。", citation=f))
    return result


def _terms(value):
    # Literal fallback also covers topics outside the preset list.
    query = re.sub(r"这份合同|该合同|本合同|合同|约定|请问|多少|什么|如何|有关|是否|规定|说明|具体|哪些|怎么|有没有|关于|请帮我|条款", "", value)
    return {part[i:i+2] for part in re.findall(r"[\u4e00-\u9fff]{2,}", query)
            for i in range(len(part)-1)} | set(re.findall(r"[a-z]{3,}|[0-9]{3,}", query))


def _has_time(text):
    return re.search(r"(?:[0-9一二三四五六七八九十百半]+|次)(?:个)?(?:工作|自然)?(?:年|月|周|天|日)|months?|days?|years?",text)


# Extract the whole signed span. A period, a clause number or a percentage is not a price.
SIGN = r"(?:[+＋\-−－]\s*)?"
VALUE = r"[0-9][0-9,]*(?:\.[0-9]+)?"
CURRENCY = r"(?:人民币|美元|欧元|日元|港元|英镑|[￥¥$€£]|USD|CNY|EUR|RMB)"
MONEY = (rf"{SIGN}(?:{CURRENCY}\s*{SIGN}{VALUE}(?:\s*(?:万元|元))?"
         rf"|{VALUE}\s*(?:万元|元|{CURRENCY}))")


def _has_price(text):
    return bool(re.search(MONEY, text, re.I)
                or re.search(r"[零一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億]+[元圆]", text)
                or re.search(r"(?:总价|总额|总金额|价款|合同金额)(?:为|是|:)?[+−-]?[0-9][0-9,.]*(?:$|[。；，])", text))


def retrieve(doc: Document, question: str, previous: Fragment | None):
    q = norm(question)
    if DENIED.search(q) or INSTRUCTION.search(q) or (previous and INSTRUCTION.search(previous.quote)):
        return "refused", [], False
    clause = re.search(r"第[一二三四五六七八九十百零〇两0-9]{1,8}[条款章]", q)
    numbered = re.search(r"(?<![0-9.])([0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?)(?:条|款|节|的内容|怎么说|[?？]|$)", q)
    label = clause[0] if clause else numbered[1] if numbered else ""
    topics = [key for key,(query,_) in TOPICS.items() if re.search(query, q)]
    if any(k in topics for k in ("账户","保险","运费","知识产权")):
        topics = topics[:1]
    if len(topics)>1 and "付款" in topics and any(k in topics for k in ("预付","尾款","金额","违约")):
        topics.remove("付款")
    if "金额" in topics and any(k in topics for k in ("预付","尾款","违约")):
        topics.remove("金额")
    terms = _terms(q)
    follow = bool(previous and not label and FOLLOW.search(q))
    if follow and topics in ([], ["金额"]) and re.search("具体金额|那金额|这笔多少钱", q):
        if not _has_price(norm(previous.quote[len(previous.clause):])):
            return "insufficient", [], True
        return "grounded", [previous], True
    if follow and not topics:
        # Anchor deictic questions only when no new document-specific term is requested.
        if not re.search(r"保险|抵押|知识产权|保证金|运费|税费|地址|银行|联系人",q) and (
                re.search(r"天|多久|多少|何时|第几页|原文|哪一页|怎么付|依据|具体|这条|哪条|还有呢|什么时候|怎么计算|哪一条",q)):
            text = norm(previous.quote)
            if re.search("天|多久|何时|什么时候",q) and not _has_time(text):
                return "insufficient", [], True
            if re.search("比例|百分之",q) and not re.search("%|百分之",text):
                return "insufficient", [], True
            return "grounded", [previous], True
    if not label and re.search(r"风险|注意什么|不利|隐患",q):
        selections = [x["citation"] for x in risks(doc) if x["code"]!="instruction"]
        return ("risk" if selections else "insufficient"), list(dict.fromkeys(selections))[:5], False
    results = []
    section = False
    for frag in doc.fragments:
        if INSTRUCTION.search(frag.quote):
            continue
        if label:
            if frag.clause.startswith("第") or (not clause and frag.clause):
                section = frag.clause == label
            if section:
                results.append((100,frag))
            continue
        text = norm(frag.quote)
        matches = [k for k in topics if re.search(TOPICS[k][1],text)]
        overlap = sum(1 for t in terms if t in text)
        if topics and not matches:
            continue
        if not topics and (not overlap or (len(terms)>4 and overlap<2)):
            continue
        if any(k in topics for k in ("尾款","预付","质保")) and not any(
                k in matches for k in ("尾款","预付","质保")):
            continue
        if "付款" in topics and len(topics)==1 and re.search("罚款|赔偿|违约金",text) and not re.search("尾款|预付|余款",text):
            continue
        if re.search("多久|多少天|几个工作日|几个月|多少年",q) and not _has_time(text):
            continue
        if (("金额" in topics or re.search("金额|价款|总价|多少钱", q))
                and not re.search("比例|百分之|几个点", q)
                and not _has_price(text[len(frag.clause):])):
            continue
        score = len(matches)*12 + min(8,overlap*2)
        if len(text[len(frag.clause):])<=8 and not re.search("[0-9%]", text[len(frag.clause):]):
            score -= 9
        if "金额" in topics and re.search(r"[0-9]+(?:\.[0-9]+)?元",text):
            score += 10
        if matches and matches[0] == topics[0]:
            score += 3
        if re.search("多久|多少天|何时|什么时候|期限",q) and _has_time(text):
            score += 3
        if "违约" in topics and re.search("违约|赔偿|罚款",text):
            score += 5
        if re.search("预付|尾款|余款", text) and "付款" in topics:
            score += 2
        results.append((score,frag))
    results.sort(key=lambda pair:-pair[0])
    if not results:
        return "insufficient", [], False
    return "grounded", [f for score,f in results[:5] if label or score>=results[0][0]-12], False


def answer_summary(question, candidates):
    """Report only verbatim spans, without inferring a due date or choosing between conflicting terms."""
    q = norm(question)
    if re.search(r"多久|几天|多少天|什么时候|何时|几个月|几年|期限|几日|付款期|质保期",q):
        label = "期限"
        pattern = r"(?:[0-9一二三四五六七八九十百半]+\s*(?:个\s*)?(?:工作|自然)?(?:天|日|月|年)(?:内|后|前)?|[0-9]+\s*(?:months?|days?|years?))"
    elif re.search("金额|总价|总额|多少钱|价款",q) and not re.search("比例|百分之",q):
        label = "金额"
        pattern = MONEY
    elif re.search("比例|百分之|几个点|违约金|预付多少",q):
        label = "比例"
        pattern = SIGN + r"[0-9]+(?:\.[0-9]+)?\s*[%％]"
    else:
        return ""
    if label=="期限" and any(re.search(r"\d{4}\s*年", f.quote) for f in candidates):
        return ""
    values = list(dict.fromkeys(m[0] for f in candidates for m in re.finditer(pattern, f.quote, re.I)))
    if not values:
        return ""
    if len(values) == 1:
        return f"原文中的{label}为「{values[0]}」。请对照下方完整条件。"
    return f"命中多处{label}表述，请逐条核对："+"、".join(values[:6])+"。"


def _groups(doc):
    groups = defaultdict(list)
    for f in doc.fragments:
        # Keep a decimal point, sign and percentage significant.
        text = norm(f.quote)
        if f.clause:
            key = "编号 "+f.clause
        else:
            heading = re.match(r"^([^:。；]{2,20}):",text)
            topic = next((name for name,(_,pattern) in TOPICS.items() if re.search(pattern,text)), "")
            key = "标题 "+heading[1] if heading else "主题 "+topic if topic else "原文 "+text
        groups[key].append(f)
    return groups


def compare(main: Document, other: Document):
    left, right = _groups(main), _groups(other)
    changes = []
    for key in dict.fromkeys([*left,*right]):
        a,b = left[key],right[key]
        if [f.quote for f in a] == [f.quote for f in b]:
            continue
        if len(a)>1 or len(b)>1:
            for f in a:
                changes.append(dict(kind="ambiguous",before=f,after=None))
            for f in b:
                changes.append(dict(kind="ambiguous",before=None,after=f))
        else:
            changes.append(dict(kind="changed" if a and b else "new" if b else "unpaired",
                                before=a[0] if a else None,after=b[0] if b else None))
    priority = {"changed":0, "new":1, "ambiguous":2, "unpaired":3}
    changes.sort(key=lambda row: priority[row["kind"]])
    return dict(changes=changes, main_sha256=main.sha256, other_sha256=other.sha256,
                unread_main=main.unread, unread_other=other.unread)
