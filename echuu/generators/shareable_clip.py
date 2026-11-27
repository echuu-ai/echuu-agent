"""Character-led clip planning, grounded review and bounded repair."""
import json
import hashlib
import re
import time
import os
from echuu.live.language import output_language_instruction, written_in_language
from .clip_schema import PLAN_SCHEMA, DRAFT_SCHEMA
from .legacy_v4 import ScriptLineV4, SYSTEM_PROMPT, parse_object, issues_for

VOICE_DESIGNS = {
    '天上欧蒂娜': {'provenance':'中文改编设计，非原作口癖','habits':['爽快、坦率，以行动支持朋友','不频繁说王子/骑士口号，不为笑点把运动万能写成笨拙或怕普通小动物','不凭空加手机录像等未经时代设定确认的器材'], 'optional_phrases':['交给我。','等一下，这得问她。'], 'limits':'最多自然使用两次，不凑口癖'},
    '月城雪兔': {'provenance':'中文改编设计；参考对白语气，非原作固定口癖',
        'habits':['先注意对方具体状态，再自然回应','对桃矢可以温和地戳穿嘴硬，直呼桃矢；对小樱更照顾','短而直率，不装糊涂，不每句话卖萌'],
        'optional_phrases':['这样啊。','你刚才还说……','那我就放心了。'],
        'limits':'每段最多自然选用一个，全篇最多两个；不要求出现，不逐段套用；不把吃饭当唯一主题',
        'references':['https://www.lingq.com/en/learn-japanese-online/courses/878239/cardcaptor-sakura-s1e1-sakura-and-the-7517519/','https://www.animatetimes.com/news/details.php?id=1745139611']},
}
SYSTEM = """你是直播杂谈编剧。交付一个观众愿意转给朋友的短视频脚本，主播本人向观众讲刚发生的一件好笑的事。
人物经历和剧情围绕本次人设、主题及已收到的弹幕礼物展开；表达参考只能影响说话节奏，不得成为新的经历来源。
写说得出口的话。以具体的对话和事件推进为主，听众不用猜隐喻就听得懂。开头抛出有趣问题，中间误会加深或人物嘴硬被事实戳穿，最后有清楚的笑点回应。人物态度温和也可以好笑。
保留用户人设与明确虚构设定；现实新闻以联网参考中有来源的最新事实为准，纠正背景里的过时信息，区分发布、预购和发售。其余已给定的故事事件，候选、正文、修复都必须保留；幽默只能来自之后的相容小插曲，不能把给定事件改成没发生、冒牌、做梦或夸口。不得虚构实际收到的弹幕或礼物。
现实产品的价格、型号、配色、参数、发布日期只能引用主题简报中有来源的明确事实；不得从训练记忆补充其他产品的价格变化、规格或销售情况。缺失事实就略去，用打工人的预算取舍制造笑点，不用编造产品消息推进剧情。
人物资料决定身份、关系和措辞。可以新编符合设定的日常事件，不冒充原作剧情；设计的中文说话习惯标记为改编设计。资料中的秘密不对观众说。
每个段落必须给听众一个新信息。让笑点来自人物说了什么、做了什么和预期反差。故事始终用第一人称回顾，故事中的朋友不在直播现场。
不要文艺散文、物件传承、触景生情、身体特写、哲理总结；不要用不是X是Y推进表达，不加随机喵或弃讲尾句。禁止便当/饭盒主题。人物爱好不等于每次的选题。
只输出请求的JSON。"""


def validate_draft(obj, budget, config):
    lines=obj.get('lines',[])
    if not isinstance(lines,list) or not 5<=len(lines)<=10:raise ValueError('clip needs 5..10 beats')
    if any(not isinstance(line,dict) for line in lines):raise ValueError('invalid clip line')
    if [l.get('id') for l in lines]!=[f'L{i+1:03d}' for i in range(len(lines))]:raise ValueError('invalid clip IDs')
    if any(not isinstance(l.get('text'),str) or not l['text'].strip() for l in lines):raise ValueError('invalid text')
    chars=sum(len(l['text']) for l in lines)
    problems=issues_for(lines,config)
    language = config.get("language")
    if language:
        for line in lines:
            if not written_in_language(line["text"], language):
                problems.append({"id": line["id"], "code": "wrong_language", "expected": language})
    if not budget['min_chars']<=chars<=budget['max_chars']:problems.append({'code':'duration','chars':chars})
    quotes=obj.get('quotables',[])
    if not isinstance(quotes,list) or not 1<=len(quotes)<=2:problems.append({'code':'quotable_count'})
    else:
        known={l['id']:l['text'] for l in lines}
        for q in quotes:
            if not isinstance(q,dict) or not isinstance(q.get('quote'),str) or not 4<=len(q['quote'])<=80 or q.get('line_id') not in known or q['quote'] not in known[q['line_id']]:problems.append({'code':'invented_quotable'})
    return problems


def validate_review(review, obj):
    if review.get('verdict') not in ('pass','revise'):raise ValueError('invalid review verdict')
    issues=review.get('issues');known={l['id']:l['text'] for l in obj['lines']}
    if not isinstance(issues,list):raise ValueError('missing review issues')
    for issue in issues:
        if issue.get('id') not in known or not issue.get('quote') or issue['quote'] not in known[issue['id']]:raise ValueError('invented review evidence')
    if (review['verdict']=='pass')!= (not issues):raise ValueError('contradictory review verdict')
    return issues


def repair_constraints(obj, budget):
    """Describe the unchanged acceptance limits and the concrete size deficit."""
    lines = obj.get('lines', []) if isinstance(obj, dict) else []
    if not isinstance(lines, list):
        lines = []
    chars = sum(
        len(line['text']) for line in lines
        if isinstance(line, dict) and isinstance(line.get('text'), str)
    )
    return {
        'min_beats': 5, 'max_beats': 10, 'preferred_beats': 7,
        'ids': 'L001, L002, ... in order, one ID per beat',
        'min_chars': budget['min_chars'], 'max_chars': budget['max_chars'],
        'current_chars': chars, 'missing_chars': max(0, budget['min_chars'] - chars),
        'excess_chars': max(0, chars - budget['max_chars']),
        'quotables': '1..2 exact substrings from the referenced spoken line',
    }


class ClipValidationError(ValueError):
    """Expose bounded validation facts to hosts without leaking model output."""

    def __init__(self, problems, budget, chars):
        self.details = {'issues': problems, 'chars': chars, 'min_chars': budget['min_chars'], 'max_chars': budget['max_chars']}
        super().__init__('clip constraints unresolved: ' + json.dumps(problems, ensure_ascii=False))


def expand_short_draft(call, draft, data, plan, budget):
    """Ask for substantive continuation of one beat; preserve all accepted text and quotes."""
    chars = sum(len(line['text']) for line in draft['lines'])
    line = min(draft['lines'], key=lambda item: len(item['text']))
    schema = {'type': 'object', 'properties': {'line_id': {'type': 'string'}, 'continuation': {'type': 'string'}}, 'required': ['line_id', 'continuation'], 'additionalProperties': False}
    prompt = '''只补写指定段落的一段自然续文，不重写整稿，不返回其他段落。
把原段落已有事实解释清楚，补入有信息量的步骤、因果或简短对话。每句简短，但续文总字数必须达到 minimum_additional_chars。
不得复述原句、填充空话、编造已收到的观众互动或把未知情况说成已经验证成功。
返回 {"line_id":"指定ID","continuation":"直接接在原段落之后的台词"}，不要重复原段落。
DATA:\n''' + json.dumps({'input': data, 'plan': plan, 'draft': draft, 'line_id': line['id'], 'minimum_additional_chars': min(budget['max_chars'] - chars, max(80, budget['min_chars'] - chars + 40)), 'maximum_additional_chars': budget['max_chars'] - chars}, ensure_ascii=False)
    expansion = call(prompt, repair_mode=True, response_schema=schema)
    if not isinstance(expansion, dict) or expansion.get('line_id') != line['id'] or not isinstance(expansion.get('continuation'), str) or not expansion['continuation'].strip():
        raise ValueError('invalid beat expansion')
    return {**draft, 'lines': [{**item, 'text': item['text'] + expansion['continuation']} if item['id'] == line['id'] else dict(item) for item in draft['lines']]}


# Problems that can be fixed on the flagged beats or the quote list alone.
LOCAL_ISSUES = frozenset({
    'defensive_contrast', 'action_direction', 'generic_tail', 'unassigned_tic',
    'wrong_language', 'quotable_count', 'invented_quotable',
})
PATCH_SCHEMA = {
    'type': 'object',
    'properties': {
        'patches': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {'id': {'type': 'string'}, 'text': {'type': 'string', 'minLength': 1}},
            'required': ['id', 'text'], 'additionalProperties': False,
        }},
        'quotables': DRAFT_SCHEMA['properties']['quotables'],
    },
    'required': ['patches', 'quotables'], 'additionalProperties': False,
}


def patch_flagged_beats(call, draft, data, problems):
    """Rewrite only the flagged beats and pick the quotes again; every other beat stays verbatim."""
    reasons = {}
    for issue in problems:
        if issue.get('id'):
            reasons.setdefault(issue['id'], []).append(issue.get('reason') or issue['code'])
    targets = [
        {'id': line['id'], 'text': line['text'], 'chars': len(line['text']), 'issues': reasons[line['id']]}
        for line in draft['lines'] if line['id'] in reasons
    ]
    prompt = '''只改写 DATA.targets 里的段落，并重新挑选引用句；不重写整稿，不返回其他段落。
每个 target 按它的 issues 改写：保留该段的事实、人物和前后衔接，字数不少于原段落的 chars。
quotables 给 1 至 2 条：line_id 是已有段落 ID，quote 是该段最终台词里逐字连续的 4 至 80 个字符，不加引号、省略号，不改标点。优先引用没有被改写的段落。
targets 为空时 patches 返回空数组，只重新挑选 quotables。
返回 {"patches":[{"id":"L001","text":"改写后的整段台词"}],"quotables":[{"line_id":"L002","quote":"正文原文","why_shareable":"原因"}]}。
DATA:\n''' + json.dumps({'input': data, 'draft': draft, 'targets': targets}, ensure_ascii=False)
    if any(issue.get('code') == 'wrong_language' for issue in problems):
        prompt += "\nRewrite every target and matching quote. " + output_language_instruction(data["language"])
    patch = call(prompt, repair_mode=True, response_schema=PATCH_SCHEMA)
    patches = patch.get('patches') if isinstance(patch, dict) else None
    if (
        not isinstance(patches, list) or not isinstance(patch.get('quotables'), list)
        or any(not isinstance(item, dict) or not isinstance(item.get('text'), str) or not item['text'].strip() for item in patches)
    ):
        raise ValueError('invalid beat patch')
    # Rewrites of beats that were not flagged are ignored; the accepted text stays.
    texts = {item['id']: item['text'] for item in patches if item.get('id') in reasons}
    if set(texts) != set(reasons):
        raise ValueError('beat patch misses a flagged beat')
    return {**draft, 'lines': [{**line, 'text': texts.get(line['id'], line['text'])} for line in draft['lines']], 'quotables': patch['quotables']}


def next_repair_step(draft, problems, budget):
    """Choose the narrowest repair that can clear the remaining problems."""
    codes = {issue.get('code') for issue in problems}
    if not isinstance(draft, dict) or 'format' in codes:
        return 'full_draft'
    if repair_constraints(draft, budget)['excess_chars']:
        return 'full_draft'
    local = codes - {'duration'}
    if not local:
        return 'expand_beat'
    return 'patch_beats' if local <= LOCAL_ISSUES else 'full_draft'


def generate_valid_draft(call, prompt, data, plan, selected, budget, config, trace):
    """Repair only what failed, within the unchanged six-call budget.

    A whole-draft rewrite often returns the same text or a shorter one, so flagged beats
    are patched in place and a short draft is expanded; the whole draft is redone only when
    it is malformed, too long, or a narrower step made no progress.
    """
    obj = None
    problems = []
    redo = False
    trace['draft_attempts'] = []
    for attempt in range(5):
        previous, known = obj, problems
        mode = 'full_draft' if attempt == 0 or redo else next_repair_step(previous, known, budget)
        redo = False
        obj = None
        try:
            if mode == 'expand_beat':
                obj = expand_short_draft(call, previous, data, plan, budget)
            elif mode == 'patch_beats':
                obj = patch_flagged_beats(call, previous, data, known)
            else:
                obj = call(prompt, repair_mode=attempt > 0)
            problems = validate_draft(obj, budget, config)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            # A bad model response is repairable; it must never escape the final
            # structure/content validator or become a partially accepted script.
            problems = [{'code': 'format', 'reason': str(exc)[:200]}]
        constraints = repair_constraints(obj, budget)
        trace['draft_attempts'].append({
            'attempt': attempt + 1, 'mode': mode, 'issues': problems,
            'chars': constraints['current_chars'],
        })
        if attempt == 0:
            trace['initial_draft'] = obj
            trace['initial_issues'] = problems
        if not problems:
            return obj
        if mode != 'full_draft':
            if any(issue.get('code') == 'format' for issue in problems):
                # Keep the usable draft; an unusable narrow answer must not replace it.
                obj, problems, redo = previous, known, True
                constraints = repair_constraints(obj, budget)
            elif problems == known:
                redo = True
        prompt = '''修复本次直播草稿，返回完整正文 JSON，不返回补丁或解释。
保留本次人设、事实和话题。简短表达指每句简洁，不得减少所要求的段落数或总字数。
按 constraints 补足有实际信息的对话和步骤，优先写7段，每段2至3个简短句子；
总字数必须在 min_chars 与 max_chars 内，missing_chars 是当前至少还缺少的字数。
不得重复同一段、堆砌空话、增添舞台说明或编造已发生的观众互动来补字数。
段落 ID 从 L001 连续编号；每段 text 为非空台词。quotables 必须逐字来自对应正文。
严格输出 {"lines":[{"id":"L001","text":"台词"}],"quotables":[{"line_id":"L001","quote":"正文原文","why_shareable":"原因"}]}。
DATA:\n''' + json.dumps({
            'input': data, 'plan': plan, 'selected': selected, 'draft': obj,
            'previous_output': trace['raw_outputs'][-1] if mode == 'full_draft' else None,
            'issues': problems, 'constraints': constraints,
        }, ensure_ascii=False)
        if any(issue.get("code") == "wrong_language" for issue in problems):
            prompt += "\nRewrite every spoken line and matching quote. " + output_language_instruction(data["language"])
        if constraints['excess_chars']:
            prompt = (
                "Shorten the draft. Return complete JSON with the same story and exact quote references. "
                "Use 7 short beats of about 50–60 characters each, including spaces and punctuation. "
                "Remove redundant speech instead of adding detail. "
                + output_language_instruction(data["language"]) + "\nDATA:\n"
                + json.dumps({"input": data, "draft": obj, "constraints": constraints}, ensure_ascii=False)
            )
    trace['remaining_issues'] = problems
    raise ClipValidationError(problems, budget, constraints['current_chars'])



def generate_clip(owner,name,persona,background,topic,language,config):
    config = {**config, "language": language}
    start=time.perf_counter();rate=float(config.get('speech_rate',1))
    if not .7<=rate<=1.3:raise ValueError('speech_rate must be .7..1.3')
    target=float(config.get('target_seconds',90))
    if not 60<=target<=120:raise ValueError('shareable clip target must be 60..120 seconds')
    # Conservative planning band; only rendered audio can establish actual duration.
    cps=float(config.get('measured_chars_per_second',4.4*rate))
    if not 1<=cps<=20:raise ValueError('invalid speech calibration')
    budget={'target_seconds':target,'min_chars':round(60*cps),'max_chars':round(min(120,target+25)*cps),'estimate_scope':'planning only; final WAV must be 60..120 seconds'}
    trace={'version':'legacy-v4-shareable-v1','status':'generating','budget':budget,'calls':0,'raw_outputs':[]}
    owner.last_trace=trace
    def call(prompt, review_mode=False, repair_mode=False, response_schema=None):
        if trace['calls']>=6:raise ValueError('clip call budget exhausted')
        trace['calls']+=1
        call_start=time.perf_counter()
        caller = getattr(owner.llm, 'call_structured', None)
        options = {'response_schema': response_schema or (DRAFT_SCHEMA if 'plan' in trace else PLAN_SCHEMA)} if callable(caller) else {}
        caller = caller if callable(caller) else owner.llm.call
        if language.startswith('en') and not review_mode and 'plan' in trace:
            prompt += "\nWrite each spoken beat as one short English sentence, about 9 words. Count letters, spaces and punctuation as characters."
        if language.split("-", 1)[0] != "zh":
            prompt += "\n" + output_language_instruction(language)
        raw=caller(prompt,system=("你是证据审查器。对照DATA.input的人设、background和topic审查DATA.draft；草稿否定用户给定的已发生事件、替换其核心对象或虚构已收到的观众互动，必须引用原句并判revise，不能作为幽默豁免。不创作、不润色、不推测不存在的原作规则。id必须复制已有L001格式，quote必须逐字复制对应行中的连续子串，不加行号、引号或省略。时长由程序检查，禁止为时长创造虚拟行。人物正常提问、回顾时态、普通动作不自动构成问题。只判断叙述事实之间真实无法共存的矛盾。角色对话中的嘴硬、撒谎、误会、反话不是事实约束；例如他说顺路实际绕远正是笑点，绝不能当逻辑冲突。叙述者从对方行为推断动机是允许的，无需对方亲口承认。只判断明确事实冲突或听不懂的因果。资料没写某个普通细节不等于冲突；比喻不是物理事实，正常目测/触感、后来发生的事无需逐步铺垫。禁止把个人文风偏好当成错误，偏好写在preferences。每个reason最多60字。最多3个问题。返回指定JSON。" if review_mode else "你是口语脚本修复编辑。必须真正修改被指出的问题；禁止复述原稿或解释修改。按用户要求返回正文JSON和引用句。以DATA.input给定事实为准；草稿中与其冲突的情节必须改掉，不能保留为反转。事实和人物关系保留，删除花哨动作特写及不是X是Y句式，直接说事件。修复时长靠新增有因果的对话，不能重复和升华。" if repair_mode else SYSTEM) + "\n" + output_language_instruction(language),max_tokens=3000,**options);trace['raw_outputs'].append(raw)
        trace.setdefault('call_details',[]).append({'review_mode':review_mode,'seconds':round(time.perf_counter()-call_start,3),'input_sha256':hashlib.sha256(prompt.encode()).hexdigest()})
        return parse_object(raw)
    data={'name':name,'persona':persona,'background':background,'topic':topic,'language':language,'speech_tics':config.get('speech_tics',[]),'voice_design':config.get('voice_design',VOICE_DESIGNS.get(name,{})),'budget':budget,'candidate_count':config.get('candidate_count',2)}
    try:
        if os.getenv('ECHUU_FAST_CLIP') == '1':
            trace['plan'] = {'mode': 'single_pass'}
            obj=call('直接写本场完整直播剧本JSON，不另做候选规划。7段，共350到450字，段落id依次L001到L007。每段提供新信息，以用户人设和本次话题为准，不能编造已发生的观众互动。未确认新品只当传闻，不编造购买、预售或实测事实。返回 {"lines":[{"id":"L001","text":"台词"}],"quotables":[{"line_id":"L001","quote":"正文中逐字一致的短句","why_shareable":"原因"}]}。JSON内部的双引号必须转义。DATA:\n'+json.dumps(data,ensure_ascii=False))
            problems=validate_draft(obj,budget,config)
            trace['initial_issues']=problems
            # Fast live mode reports quality/duration advice without another model call.
            # validate_draft still raises on malformed lines, missing text or invalid IDs.
            trace['quality_warnings'] = problems
            trace.update(status='completed',final_draft=obj,chars=sum(len(l['text']) for l in obj['lines']),semantic_status='skipped',audio_status='not_measured')
            return [ScriptLineV4(id=l['id'],text=l['text'],stage='Hook' if i==0 else 'Resolution' if i==len(obj['lines'])-1 else 'Build-up',interruption_cost=.4,key_info=[]) for i,l in enumerate(obj['lines'])]
        plan=call('''设计一个值得分享的角色杂谈clip。按DATA.candidate_count生成不同事件候选，选择更有看点的。事件必须有人想得到什么、有人说了什么、实际做了什么。必须是轻松好笑的事件：具体对话中的可理解误会或嘴硬被揭穿，不做温情成长故事，禁止把物件修好当情感升华，禁止使用赋权/关系升维/静默成长这类解释。只安排两三个角色，日常小事无需陌生人和上一代往事。不能把人物爱好机械改成物件故障；避免饭盒装不下/换盒子这类无关系变化事件。用户指定事件必须保留，可扩展相容普通经历，不编造原作正史。不要预设观众在场发生过互动。
每个候选含id、premise、expectation、surprise、resolution、character_choice、share_reason。选择要解释为什么观众会继续听；落差必须能从行动和对话中理解。幽默不是强行比喻、网络术语或羞辱别人。
返回 {candidates:[...],selected_id,selection_reason,voice_design:{provenance:"中文改编设计，非原作口癖",habits:[],optional_phrases:[],frequency_limit:"全篇最多两次自然使用"}}。已有voice_design优先，没有就按人格设计不同的表达习惯。不要写正文。
DATA:\n'''+json.dumps(data,ensure_ascii=False))
        candidates=plan.get('candidates',[])
        if not 1<=len(candidates)<=3 or len({c.get('id') for c in candidates})!=len(candidates):raise ValueError('invalid candidate set')
        selected=next((c for c in candidates if c.get('id')==plan.get('selected_id')),None)
        if not selected or not all(selected.get(k) for k in ('premise','expectation','surprise','resolution','character_choice','share_reason')):raise ValueError('missing humor event')
        if data['voice_design']:
            plan['voice_design']=data['voice_design']
        if not isinstance(plan.get('voice_design'),dict) or not plan['voice_design'].get('provenance'):
            raise ValueError('missing voice design provenance')
        trace['plan']=plan
        prompt='''根据选中的事件写完整60–120秒口头clip。必须写7段，每段约50–65个字符，总计约350–450字（以预算为准）。不能交一个150字的大纲。用实质对话和递进支撑，禁止重复铺垫、动作旁白、抽象感悟凑字数。开头有听下去的问题，中间至少两次新信息推进，结尾兑现开头。1–2句能单独引用的有趣话必须长在故事里，贴这个人物，不能只是给物件加人格。口吻是对直播观众聊趣事，可以有接话、复述对方的原话和轻轻吐槽；每个对话来回有实际信息，不要像默片只描写人的手、表情和动作。不要每段重新开场，不要介绍自己人设。
返回 {lines:[{id:"L001",text:"可直接说的台词"}...5至10段],quotables:[{line_id,quote:"对应正文精确原文",why_shareable}]}。
DATA:\n'''+json.dumps({'input':data,'plan':plan,'selected':selected},ensure_ascii=False)
        if '喵' not in ' '.join(str(tic) for tic in data['speech_tics']):
            # The validator rejects the character anywhere; say so before the first draft.
            prompt+='\n人物没有配置喵口癖：正文不能出现“喵”字，写到猫叫用“叫了一声”这类说法。'
        obj=generate_valid_draft(call,prompt,data,plan,selected,budget,config,trace)
        trace.update(status='completed',final_draft=obj,chars=sum(len(l['text']) for l in obj['lines']),semantic_status='skipped',audio_status='not_measured')
        return [ScriptLineV4(id=l['id'],text=l['text'],stage='Hook' if i==0 else 'Resolution' if i==len(obj['lines'])-1 else 'Build-up',interruption_cost=.4,key_info=[]) for i,l in enumerate(obj['lines'])]
    except Exception as exc:
        trace.update(status='needs_review',error_type=type(exc).__name__);raise
    finally:trace['generation_seconds']=round(time.perf_counter()-start,3)
