"""Role facts for job and internship postings: family, level, workplace, city.

Pure and deterministic (no network, no AI). Everything is read from the posting's
own title, location and the structured fields its board gave (department, remote
flag, employment type, the sweep's description-based experience reading).
Unknown is a valid answer: a fact is only set when a rule names it, never guessed.

``facts(row)`` is the one entry point the D1 projection uses (``pipeline.rowshape``).

* ``family``: one of ``FAMILIES`` (``other`` when no rule matches).
* ``level``: one of ``LEVELS`` or ``None``. The early-career vocabulary is the
  sweep's own (``core.filters``: internship words, EARLY, EARLY_LEVEL) so the
  served level agrees with what the sweep admitted; senior words outrank weak
  early words ("Senior Associate") exactly as ``filters.stage_of`` does.
* ``workplace``: ``onsite`` / ``hybrid`` / ``remote`` or ``None``. A board's
  structured field wins; otherwise only an explicit word in the location or
  title counts ("Remote", "Hybrid", "On-site", "Home Office", "remoto", ...).
  A plain city is never read as onsite.
* ``city``: a normalised city name (Bengaluru, Gurugram, New Delhi, Mumbai,
  London, ...) or ``None``: the first known city named in the location. India
  names come from ``core.quality.CITY_ALIASES`` (the sweep's own list); a city
  whose country disagrees with the row's country is dropped.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import filters, jobmeta, quality

# --------------------------------------------------------------------------- #
# Vocabulary
# --------------------------------------------------------------------------- #
FAMILIES = (
    "sde_backend", "sde_frontend", "sde_fullstack", "sde_general", "mobile",
    "ml_ai", "data_science", "data_engineering", "data_analytics",
    "devops_sre_cloud", "security", "qa_testing", "embedded_hardware", "it_support",
    "core_engineering", "research_science",
    "product_management", "design", "program_project", "consulting",
    "finance", "sales", "marketing_growth", "customer_success_support",
    "operations", "hr_people", "legal", "content",
    "healthcare", "education", "skilled_trades", "hospitality_retail",
    "other",
)
LEVELS = ("intern", "entry", "mid", "senior", "lead_staff", "manager", "director_plus")
WORKPLACES = ("onsite", "hybrid", "remote")


def fold(text: Any) -> str:
    """Lower-case, NFKC, accents stripped from Latin/Greek/Cyrillic letters only
    (a Japanese dakuten is part of the letter and is kept), whitespace collapsed."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    out = []
    for ch in s:
        if ord(ch) < 0x2000:
            out.append("".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c)))
        else:
            out.append(ch)
    return " ".join("".join(out).casefold().split())


def _rx(words: str, cjk: str = "") -> "re.Pattern[str]":
    """Latin alternatives are word-bounded; CJK alternatives (no word breaks) match anywhere."""
    parts = [r"\b(?:" + words + r")\b"] if words else []
    if cjk:
        parts.append("(?:" + cjk + ")")
    return re.compile("|".join(parts))


# --------------------------------------------------------------------------- #
# Family
# --------------------------------------------------------------------------- #
# Ordered rules, first match wins. The ROLE NOUN decides, not an adjective
# (filters.discipline_of's lesson): "Technical Recruiter" is hr_people, "Sales
# Engineer" is sales, "AI-Enabled Copywriter" is content. So compound role nouns
# come first, then non-technical role nouns, then technical specialties, and the
# generic software title last ("Software Engineer, Backend" is sde_backend).
_FAMILY_RULES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    # --- 1. compound role nouns that name the job outright -------------------
    ("security", _rx(
        r"cyber\s*-?\s*security|cybersecurity|cyber|infosec|information\s+security|information\s+protection|"
        r"appsec|application\s+security|information\s+assurance|analyst,?\s+(?:cyber\s+)?security|product\s+security|cloud\s+security|network\s+security|"
        r"security\s+(?:engineer\w*|analyst|architect|researcher|scientist|operations|specialist|consultant|"
        r"software|developer|automation)|"
        r"penetration\s+test\w*|pen\s*tester|red\s+team|blue\s+team|soc\s+analyst|threat\s+\w+|malware|"
        r"vulnerability|security\s+(?:control|assessor|compliance)|detection\s+(?:and|&)\s+response|identity\s+(?:and|&)\s+access|iam\s+engineer|"
        r"devsecops|ciso|ai\s+security|security\s+engineering",
        r"セキュリティ|信息安全|网络安全")),
    ("devops_sre_cloud", _rx(r"site\s+reliability|sre|devops|dev\s+ops")),
    ("finance", _rx(r"credit\s+(?:analyst|risk|officer|underwrit\w*)|market\s+risk|risk\s+associate|financial\s+(?:reporting|analyst|planning|controller)|"
                    r"pricing\s+(?:specialist|analyst)|insurance\s+(?:advisor|agent|broker)")),
    ("it_support", _rx(r"it\s+asset|it\s+support|help\s*desk|service\s+desk|desktop\s+support|collaboration\s+platforms?|pc\s+(?:network\s+)?support|network\s+support|"
                       r"sap\s+[\w\s]{0,30}administrator|m365|office\s+365\s+administrator")),
    ("data_science", _rx(
        r"data\s+scien\w+|decision\s+scien\w+|statistician|biostatistic\w*|"
        r"(?:product|marketing|research)\s+scientist,?\s+(?:analytics|data)",
        r"データサイエンティスト|数据科学")),
    ("data_engineering", _rx(
        r"data\s+(?:engineer\w*|platform|infra\w*|pipelines?|warehouse|architect\w*|ops)|"
        r"analytics\s+engineer\w*|etl|elt\s+developer|big\s+data|spark|databricks|snowflake\s+(?:engineer|developer)|"
        r"datenbank\w*|database\s+(?:engineer|administrator|developer)|db\s+administrator|dba",
        r"データエンジニア|数据工程")),
    ("data_analytics", _rx(
        r"data\s+(?:analyst|analytics|analysis|insights?)|(?:bi|business\s+intelligence)\s+(?:analyst|developer|engineer)|"
        r"business\s+intelligence|(?:reporting|insights?|analytics|mis)\s+analyst|"
        r"tableau|dashboard\w*|power\s*bi|business\s*(?:/\s*systems)?\s+analyst|product\s+analy\w+|analytics\s+(?:associate|specialist|manager|lead)|"
        r"datenanaly\w*|analista\s+de\s+datos|analyste\s+de\s+donnees",
        r"データアナリスト|数据分析")),
    ("ml_ai", _rx(
        r"machine\s+learning|ml\s*(?:ops|engineer\w*|scientist|researcher|infra\w*|platform)|mlops|"
        r"deep\s+learning|(?:ai|a\.i\.|genai|gen\s+ai|llm)\s*/?\s*(?:ml\s+)?(?:engineer\w*|researcher|scientist|developer|research)|"
        r"applied\s+(?:ai|ml|scientist)|artificial\s+intelligence|computer\s+vision|nlp|"
        r"natural\s+language|multimodal|ia\s+generativ\w*|intelligence\s+artificielle|inteligencia\s+artificial|agentic|ai\s+(?:enablement|platforms?|agents?)|llms?|large\s+language|generative\s+ai|reinforcement\s+learning|"
        r"perception\s+engineer|inference|pre-?training|post-?training|model\s+(?:training|optimi[sz]ation|evaluation)|"
        r"ki-?(?:entwickler|ingenieur|engineer)|ingeniero\s+de\s+(?:ia|machine\s+learning)",
        r"機械学習|人工知能|ディープラーニング|算法工程师|机器学习|MLエンジニア|mlエンジニア|AIエンジニア|aiエンジニア")),

    # --- 2. non-technical role nouns (they beat technical adjectives) --------
    ("legal", _rx(
        r"lawyer|attorney|counsel|paralegal|legal|patent\w*|intellectual\s+property|solicitor|barrister|advocate|notary|jurist\w*|"
        r"litigation|ethics|compliance\s+(?:partner|manager|specialist|analyst)|compliance\s+(?:officer|counsel)|company\s+secretary|privacy\s+(?:counsel|officer)|dpo|"
        r"abogad[oa]|avvocat[oa]|avocat\w*|rechtsanwalt\w*|anwalt\w*|juriste|"
        r"contracts?\s+(?:manager|specialist|administrator)|pqe",
        r"法務|弁護士|律师")),
    ("hr_people", _rx(
        r"recruit\w*|recrut\w*|reclut\w*|talent\s+(?:acquisition|partner|sourc\w+|management)|sourcer|headhunt\w*|"
        r"hr|hrbp|human\s+resources?|people\s+(?:partner|operations|ops|team|business\s+partner|experience)|"
        r"payroll|compensation|benefits\s+(?:specialist|analyst|administrator)|learning\s+(?:and|&)\s+development|"
        r"l&d|trainer|training\s+officer|training\s+(?:specialist|coordinator|manager)|onboarding\s+specialist|"
        r"recursos\s+humanos|ressources\s+humaines|personalreferent\w*|personalwesen",
        r"人事|採用担当|招聘(?:专员|经理|主管)|人力资源")),
    ("healthcare", _rx(
        r"nurse|nursing|lmsw|lna|hospitalist|asistent\w*\s+medical|rn|lpn|cna|crna|np|physician|doctor|surgeon|psychiatr\w*|psycholog\w*|therapist|"
        r"therapy|pharmacist\w*|pharmacy|pharmacie|medical\s+(?:advisor|affairs|science\s+liaison)|case\s+management|dental|dentist|hygienist|medical\s+(?:assistant|doctor|officer|scribe|technologist)|"
        r"sonograph\w*|radiolog\w*|radiograph\w*|anesthe\w*|clinician|caregiver|care\s+(?:assistant|worker|aide)|"
        r"patient|phlebotom\w*|veterinar\w*|vet\s+tech|emt|paramedic|midwife|optometr\w*|optician|"
        r"physiotherap\w*|chiropract\w*|audiolog\w*|dietitian|nutritionist|pediatric\w*|cardiac|oncolog\w*|"
        r"behavior\s+technician|behaviou?r\s+therapist|counsel(?:l)?or\s+\(?(?:lcsw|lpc|lmft)|lcsw|lmft|"
        r"social\s+work\w*|msw|community\s+health|care\s+management|case\s+manager|dermatolog\w*|surgical|histotech\w*|clinical\s+provider|healthcare\s+assistant|pca|home\s+health|hospice|clinic\s+(?:assistant|manager)|medical\s+examiner|"
        r"krankenpfleg\w*|pflege\w*|arzt|arztin|enfermer[oa]|infirmi\w*|medico|sjukskoterska|"
        r"forskningssjukskoterska|apotheker\w*|zahnarzt\w*",
        r"看護|医師|薬剤師|醫療|医疗|护士")),
    ("education", _rx(
        r"teacher|teaching|instructional\s+design\w*|tutor|instructor|lecturer|professor|faculty|educator|preschool|kindergarten|"
        r"(?:sports?|basketball|football|soccer|swim\w*|tennis|fitness|youth|instructional|academic|life|lifestyle|career)\s+coach|"
        r"coach|academic\s+counsel(?:l)?or|camp\s+counsel(?:l)?or|student\s+(?:life|success|affairs)|"
        r"curriculum|school\s+(?:counsel\w*|psycholog\w*)|admissions\s+counsel\w*|"
        r"lehrer\w*|profesor\w*|enseignant\w*|docente|maestr[oa]|insegnante",
        r"講師|教師|教员|老师")),
    ("customer_success_support", _rx(
        r"customer\s+(?:success|support|service|care|experience|operations|happiness|advocate)|"
        r"client\s+(?:success|support|service)|cx\b(?!\s+solutions\s+account)|"
        r"(?:technical|tech|product|application|it)?\s*support\s+(?:engineer|specialist|analyst|agent|associate|representative|executive)|"
        r"support\s+(?:engineer\w*|specialist|associate|agent)|help\s*desk|service\s+desk|call\s+cent(?:er|re)|"
        r"contact\s+cent(?:er|re)|product\s+support|after\s*-?sales|switchboard|(?:beneficiary|member|patient|guest)\s+services?\s+representative|suporte|soporte|escalation\s+engineer|implementation\s+(?:specialist|consultant|manager)|"
        r"onboarding\s+(?:manager|specialist)|account\s+manager|telecall\w*|"
        r"atencion\s+al\s+cliente|servicio\s+al\s+cliente|service\s+client\w*|kundenservice|kundenbetreuer\w*",
        r"カスタマーサクセス|カスタマーサポート|客服|客户成功")),
    ("sales", _rx(
        r"sales\w*|vendas|handelsvertreter\w*|project\s+developer|business\s+developer|account\s+executive|ae|sdr|bdr|business\s+development|biz\s*dev|bd\s+(?:executive|manager|associate)|"
        r"presales|pre-?sales|solutions?\s+(?:engineer|consultant|architect|specialist)|sales\s+engineer|"
        r"inside\s+sales|lead\s+generation|key\s+account\w*|territory\s+manager|channel\s+partner\w*|"
        r"partnerships?\s+(?:manager|lead|associate|executive)|go[\s-]?to[\s-]?market|gtm|revenue\s+(?:associate|representative)|"
        r"loan\s+officer|mortgage\s+(?:loan\s+)?(?:originator|advisor|consultant)|insurance\s+agent|"
        r"vendedor\w*|vendeur\w*|comercial\w*|commercial|ventas|ventes|vertrieb\w*|verkauf\w*|"
        r"ejecutivo\s+de\s+cuentas|account\s+manager\s+sales|salesperson",
        r"(?<!非)営業|プリセールス|销售|銷售|医药代表")),
    ("marketing_growth", _rx(
        r"marketing|marketer|growth|retail\s+media|media\s+relations|spokes\w+|events?\s+(?:specialist|manager|coordinator|associate|lead)|seo|sem|ppc|performance\s+marketing|brand\s+(?:manager|strategist|marketing|associate)|"
        r"social\s+media|community\s+(?:manager|specialist|lead|associate)|(?:corporate|internal|external|marketing)\s+communications?|communications?\s+(?:manager|specialist|associate|intern|lead|director|officer|coordinator|executive|advisor)|public\s+relations|pr\s+(?:manager|specialist|executive)|"
        r"influencer|affiliate|demand\s+generation|lifecycle|crm\s+(?:manager|specialist|executive)|events?\s+(?:manager|coordinator|marketing)|"
        r"media\s+(?:buyer|planner)|advertising|campaign",
        r"マーケティング|广报|市场营销|广告|投放")),
    ("content", _rx(
        r"copywriter|copy\s+writer|writer|editor|editorial|content|journalist|reporter|translator|translation|"
        r"interpret\w*|locali[sz]ation(?!\s+(?:and|&)\s+mapping)|videograph\w*|subtitl\w*|proofread\w*|transcri\w*|technical\s+writ\w*|"
        r"documentation\s+(?:engineer|specialist)|video\s+editor|podcast|redacteur\w*|redactor\w*|traduct\w*|ubersetzer\w*",
        r"ライター|編集|翻訳|转录|轉錄|翻译")),
    ("design", _rx(
        r"\w*designer\w*|ux|ui\s*/?\s*ux|ui\s+design\w*|user\s+experience|user\s+interface|interaction\s+design|"
        r"visual\s+design|graphic|illustrat\w*|art\s+director|creative\s+director|animator|motion\s+design\w*|"
        r"3d\s+artist|concept\s+artist|artist|ux\s+research\w*|design\s+(?:lead|manager|director|system\w*)|"
        r"disenador\w*|designer\w*|gestalter\w*|diseno",
        r"デザイナー|设计师")),
    ("product_management", _rx(
        r"product\s+(?:manager|owner|management|lead|director|head|strategist|operations\s+manager)|"
        r"(?:head|vp|director)\s+of\s+product|chief\s+product|apm|associate\s+product\s+manager|"
        r"technical\s+product\s+manager|tpm\s+product|product\s+specialist|"
        r"produktmanager\w*|produktchef\w*|product\s+owner\w*|gerente\s+de\s+producto|chef\s+de\s+produit",
        r"プロダクト\s*マネージャー|产品经理")),
    ("program_project", _rx(
        r"project\s+(?:manager|management|coordinator|lead|leader|engineer|director|officer|associate|controller|analyst)|"
        r"program(?:me)?\s+(?:manager|management|coordinator|lead|director|officer|associate|specialist|analyst)|"
        r"technical\s+program\s+manager|project\s+controls?|tpm|pmo|scrum\s+master|agile\s+coach|delivery\s+(?:manager|lead)|"
        r"portfolio\s+manager\s+(?:it|pmo)|projektleiter\w*|projektmanager\w*|chef\s+de\s+projet|"
        r"gestor\s+de\s+proyectos|jefe\s+de\s+proyecto|project\s+planner",
        r"プロジェクト\s*マネージャー|项目经理")),
    ("finance", _rx(
        r"financ\w*|accountant|accounting|accounts\s+(?:payable|receivable|executive|assistant|officer)|"
        r"bookkeep\w*|audit\w*|tax|treasury|controller|controlling|fp&a|underwrit\w*|actuar\w*|"
        r"credit\s+(?:analyst|risk|officer|manager)|risk\s+(?:analyst|manager)|investment\w*|investor\s+relations|"
        r"banking|banker|equity|private\s+equity|venture\s+capital|portfolio\s+(?:manager|analyst)|trader|trading|"
        r"quant\w*|wealth|asset\s+management|billing|collections?\s+(?:specialist|agent|analyst)|"
        r"chartered\s+accountant|claims?\s+(?:examiner|adjuster|processor|specialist|analyst)|insurance\s+(?:processor|analyst|specialist|graduate)|risk\s+management|internal\s+control|client\s+advisor|private\s+(?:client|banker)|relationship\s+banker|personal\s+banker|cpa|acca|reconciliation|financial\s+close|"
        r"buchhalt\w*|contabl\w*|contador\w*|comptab\w*|finanz\w*",
        r"経理|財務|会计|财务")),
    ("consulting", _rx(
        r"consult\w*|advisory|strategy\s+(?:analyst|associate|consultant|manager)|management\s+consult\w*|"
        r"berater\w*|consultor\w*",
        r"コンサルタント|顾问")),
    ("hospitality_retail", _rx(
        r"waiter|waitress|waiter\s*/\s*tress|(?:food|banquet|restaurant|cocktail)\s+server|^server$|bartender|barista|chef(?!\s+de\s+(?:departement|projet|produit|service|equipe|mission))|cook|sous\s+chef|kitchen|culinary|"
        r"housekeep\w*|room\s+attendant|front\s+desk|receptionist|concierge|guest\s+(?:relations|services|experience)|"
        r"host(?:ess)?|hotel|restaurant|retail|store\s+(?:associate|manager|assistant)|shop\s+assistant|cashier|"
        r"beauty\s+(?:consultant|advisor)|visual\s+merchandis\w*|merchandiser|attendant|rezeption\w*|(?:bakery|sushi|produce|deli|grocery|meat|seafood|floral|dairy|frozen)\s+(?:foods?\s+)?(?:clerk|associate|manager|team\s+member)|cake\s+decorator|stocker|stocking|store\s+supervisor|shift\s+supervisor|restaurant\s+team\s+member|team\s+member|crew\s+member|sales\s+assistant|stylist|cabin\s+crew|flight\s+attendant|"
        r"camarer[oa]|cocinero|kellner\w*|koch|serveur\w*|cuisinier\w*",
        r"接客|店員|服务员|販売")),
    ("research_science", _rx(
        r"postdoc\w*|\w*laborant\w*|post-?doctoral|research\s+(?:associate|assistant|fellow|scientist|technologist|technician|coordinator|"
        r"engineer|specialist|officer|analyst)|researcher|scientist|chemist|biologist|physicist|geologist|"
        r"microbiolog\w*|biochem\w*|laboratory|lab\s+(?:technician|assistant|manager|scientist)|clinical\s+research|"
        r"phd\s+(?:position|student|candidate|researcher)|doctoral|doktorand\w*|wissenschaftl\w*|investigador\w*|chercheur\w*",
        r"研究員|研究员|研究者")),

    # --- 3. technical specialties --------------------------------------------
    ("mobile", _rx(
        r"android|ios|(?:engineer\w*|developer)\s*[(,-]+\s*mobile|mobile\s+(?:app\w*|application|developer|engineer\w*|software|dev)|flutter|react\s+native|"
        r"swift(?:ui)?|kotlin|xamarin|app\s+developer",
        r"モバイル|アンドロイド|移动端")),
    ("sde_fullstack", _rx(
        r"full\s*-?\s*stack|fullstack|mern|mean\s+stack|lamp|ruby\s+on\s+rails|rails|django",
        r"フルスタック|全栈")),
    ("sde_frontend", _rx(
        r"front\s*-?\s*end|frontend|(?:engineer\w*|developer)\s*[(,\-\u2013]+\s*ui|web\s+(?:developer|engineer|ui)|ui\s+(?:engineer|developer)|react(?:\.?js)?|"
        r"angular|vue(?:\.?js)?|javascript|typescript|next\.?js|html|css",
        r"フロントエンド|前端")),
    ("sde_backend", _rx(
        r"back\s*-?\s*end|backend|server\s*-?\s*side|api\s+(?:engineer|developer)|java|golang|go\s+developer|"
        r"python\s+developer|\.net|dotnet|c#|node(?:\.?js)?|php|ruby|scala|elixir|distributed\s+systems|"
        r"microservices|spring\s+boot",
        r"バックエンド|后端|サーバーサイド")),
    ("devops_sre_cloud", _rx(
        r"devops|dev\s+ops|sre|site\s+reliability|reliability\s+engineer\w*|cloud|platform\s+engineer\w*|"
        r"infrastructure\s+engineer\w*|infra\s+engineer|(?:software|platform|cloud|compute|ai|ml)\s+infrastructure|"
        r"infrastructure\s*(?:-|,)\s*(?:software|platform|cloud)|kubernetes|k8s|terraform|aws|azure|gcp|"
        r"systems?\s+administrator|sysadmin|linux\s+(?:engineer|administrator)|network\s+(?:engineer|administrator|architect)|"
        r"observability|telemetry|build\s+(?:and|&)\s+release|release\s+engineer|production\s+engineer",
        r"インフラ|クラウド|运维|云计算")),
    ("embedded_hardware", _rx(
        r"embedded|firmware|hardware|dsp|formal\s+verification|physical\s+design|nand|dram|memory\s+(?:design|test)|fpga|asic|vlsi|rtl|soc\b|silicon|semiconductor|chip|pcb|ecad|"
        r"electronics?|electronic\s+engineer|analog|digital\s+design|design\s+verification|dv\s+engineer|"
        r"rf\b|radio\s+frequency|antenna|signal\s+integrity|power\s+electronics|robotics?|mechatroni[ck]\w*|"
        r"autonomy|avionics|sensor\w*|photonics|optical\s+engineer|testbench|"
        r"elektronik\w*|hardwareentwickl\w*",
        r"組込み|組み込み|ハードウェア|硬件|嵌入式|半導体")),
    ("qa_testing", _rx(
        r"qa|quality\s+assurance|software\s+quality|"
        r"sdet|test\s+(?:engineer\w*|automation|analyst|lead)|tester|testing|automation\s+test\w*|"
        r"engineer\s+in\s+test|qe\s+engineer|quality\s+engineering\s+teams?|testautomat\w*",
        r"テストエンジニア|品質保証|测试")),
    ("it_support", _rx(
        r"it\s+(?:support|executive|technician|specialist|administrator|analyst|engineer|helpdesk|help\s+desk|operations|field\s+technician|systems)|"
        r"desktop\s+support|end\s*-?\s*user\s+(?:support|computing)|information\s+technology|"
        r"(?:mac|windows)\s*/?\s*(?:mac|windows)?\s+support|it-?(?:support|administrator|spezialist)\w*",
        r"情報システム|社内SE|社内se")),
    ("core_engineering", _rx(
        r"mechanical|civil|field\s+service\s+engineer\w*|elektrotechni\w*|structural|chemical\s+engineer\w*|process\s+(?:engineer\w*|integration)|manufacturing|"
        r"industrial\s+engineer\w*|production\s+engineer\w*|quality\s+(?:control\s+)?engineer\w*|"
        r"aerospace|propulsion\s+engineer\w*|thermal\s+engineer\w*|mass\s+properties|ndt|cnd|non-?destructive|bio-?medical\s+engineer\w*|continuous\s+improvement|materials?\s+engineer|metallurg\w*|piping|hvac\s+engineer|"
        r"electrical\s+(?:engineer\w*|design)|energy\s+engineer|power\s+(?:systems|plant)|"
        r"validation\s+engineer|reliability\s+engineer|field\s+engineer|maintenance\s+engineer|"
        r"automotive\s+engineer|cad|cae|design\s+engineer|npi|cmp|cleanroom|contamination\s+control|"
        r"environmental\s+(?:engineer|scientist)|geotechnical|surveyor|estimator|site\s+engineer|"
        r"construction\s+(?:engineer|manager)|plant\s+engineer|facilit\w+\s+engineer|factory|"
        r"integration\s+engineer|(?:equipment|nuclear|reliability|installation|commissioning|safety|ehs|hse|transmission|packaging|test|space|systems)\s+engineer\w*|systems\s+engineering|ehs|hse|lidar|flight\s+physics|launch\s+engineer|fuel\s+systems|human\s+factors|"
        r"graduate\s+engineer\s+trainee|get|engineer\s+trainee|"
        r"maschinenbau\w*|konstrukteur\w*|ingenieur\s+(?:mecanique|civil|procede)\w*|ingeniero\s+(?:mecanico|civil|industrial)",
        r"機械設計|生産技術|工艺工程师|机械")),

    # --- 4. remaining non-technical role nouns -------------------------------
    ("skilled_trades", _rx(
        r"technician\w*|technicien\w*|\w*techniker\w*|tecnico|tech|toolmaker|mechanic|electrician|plumb\w*|welder|welding|fitter|"
        r"machinist|die\s+(?:maker|setter)|bindery|capataz|\w*bezorger|warehouse\s+\w+|operator|operative|driver|courier|delivery\s+(?:driver|associate|rider|executive|partner|boy|helper)|foreman|guarda|forklift|warehouse\s+(?:associate|worker|operative|operator)|"
        r"fabricat\w*|installer|installation\s+(?:specialist|technician)|inspector|assembler|assembly|"
        r"carpenter|joiner|painter|bead\s+blaster|blaster|laborer|labourer|construction\s+worker|"
        r"(?:security|safety)\s+(?:officer|guard|staff)|guard|custodian|janitor|cleaner|groundskeeper|"
        r"maintenance\s+(?:worker|technician|associate)|rigger|crane|hvac|sheet\s+metal|rail|picker|packer|"
        r"production\s+(?:associate|worker|operative|operator)|storekeeper|material\s+handler|loader|"
        r"lager\w*|freight|shipping\s+associate|checker|operario|soldador|elektriker\w*|mecanicien\w*",
        r"作業員|技術員|技工|司机")),
    ("operations", _rx(
        r"operations?|ops|supply\s+chain|logistic\w*|procurement|purchas\w*|buyer|sourcing|planner|planning|"
        r"inventory|order\s+management|fulfil{1,2}ment|supplier\w*|dispatch\w*|scheduler|coordinator|administrat\w*|admin|office\s+manager|"
        r"executive\s+assistant|personal\s+assistant|assistant|clerk|secretary|data\s+entry|back\s+office|"
        r"facilities|workplace\s+(?:manager|experience)|business\s+operations|strategy\s+(?:and|&)\s+operations|"
        r"chief\s+of\s+staff|supervisor|governance|compliance|vendor\s+management|import|export|customs|"
        r"einkauf\w*|logistik\w*|compras|achats",
        r"事務|物流|采购|运营")),
    # --- 5. generic software title (only when no specialty above matched) -----
    ("sde_general", _rx(
        r"software|sde|swe|sde\s*-?\s*(?:i{1,3}|[1-3])|programmer|programming|developer|coder|"
        r"member\s+of\s+(?:the\s+)?technical\s+staff|mts|founding\s+engineer|product\s+engineer|"
        r"forward\s+deployed\s+engineer|applications?\s+engineer|"
        r"entwickler\w*|softwareentwickl\w*|desarrollador\w*|developpeur\w*|sviluppatore|programador\w*|"
        r"ingeniero\s+de\s+software|ingenieur\s+logiciel|\w*logiciel\w*|engenheiro\s+de\s+software",
        r"ソフトウェア|エンジニア|プログラマ|开发|開発|程序员|软件")),
)

# Department/team names a board gives (Greenhouse departments, Workday job
# families): used only when the title names no family. filters.py warns that a
# board's own category can be wrong, so it never overrides the title.
_DEPT_RULES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = tuple(
    (fam, rx) for fam, rx in _FAMILY_RULES if fam not in ("skilled_trades", "operations", "hospitality_retail"))
_DEPT_GENERIC = re.compile(r"\b(?:engineering|r&d|technology|tech|product\s+development)\b")


def family_of(title: Optional[str], department: Optional[str] = None) -> str:
    """The role family named by the title; else by the department; else ``other``."""
    t = fold(title)
    for fam, rx in _FAMILY_RULES:
        if rx.search(t):
            return fam
    d = fold(department)
    if d:
        for fam, rx in _DEPT_RULES:
            if rx.search(d):
                return fam
    return "other"


# --------------------------------------------------------------------------- #
# Level
# --------------------------------------------------------------------------- #
# Strong early-career forms: the sweep's EARLY vocabulary (filters.EARLY, minus
# the internship words, which decide ``intern``) plus Indian and graduate forms.
_ENTRY_STRONG = re.compile(
    r"\b(?:junior|jr\.?|jnr|fresher|freshers|fresh\s+grad\w*|new\s+grad\w*|recent\s+grad\w*|college\s+grad\w*|"
    r"university\s+grad\w*|graduate\s+(?:programme|program|scheme|engineer|trainee|developer|analyst|hire|role|"
    r"associate|consultant|scientist|software|rotational|position|opportunit\w*|intake|entry)|"
    r"graduates?\s*(?:20\d\d|\)|\])|(?:20\d\d|bachelor'?s|master'?s|phd)\s+(?:grads?|graduates?)|new\s+phd|"
    r"entry[\s-]?level|early[\s-]?careers?|emerging\s+talent|campus(?:\s+hir\w*)?|"
    r"management\s+trainee|graduate\s+engineer\s+trainee|get|engineer\s+trainee|trainee\s+engineer|"
    r"officer\s+trainee|associate\s+trainee|trainee|traineeship|apprentice\w*|"
    r"0\s*(?:-|to|–)\s*[12]\s*(?:years?|yrs?)|absolvent\w*|berufseinsteiger\w*|einsteiger\w*|"
    r"recien\s+(?:graduad\w*|titulad\w*)|jeune\s+diplome\w*|neolaureat\w*|"
    r"(?:sde|swe)\s*-?\s*(?:1|i)|level\s*[- ]?\s*1|l1)\b"
    r"|新卒|第二新卒|未経験|应届")
# Roman / numeric grade after a role noun: "Engineer I", "Specialist 2", "Member I".
_GRADE_NOUN = (r"(?:engineer|developer|analyst|specialist|associate|technician|therapist|scientist|consultant|"
               r"representative|coordinator|accountant|administrator|designer|programmer|member|operator|"
               r"inspector|officer|assistant|underwriter|planner|sde|swe|mts|technologist|agent|nurse|advisor|executive|"
               r"custodian|banker|clerk|machinist|mechanic|electrician|assembler|driver|teller|engenheir[oa]|"
               r"ingenier[oa]|ingenieur|analista|tecnic[oa]|nurse|pharmacist|scientist)")
_GRADE = re.compile(r"\b" + _GRADE_NOUN + r"\s*-?\s*(i{1,3}|iv|v|[1-5])(?:\s*(?:/|or)\s*(i{1,3}|iv|v|[1-5]))?(?![\w.])")
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}

_DIRECTOR = re.compile(
    r"\b(?:director|directeur|directrice|directora?|direktor\w*|vp|svp|evp|avp|vice[\s-]+president|"
    r"head\s+of|global\s+head|chief|cto|ceo|cfo|coo|ciso|cmo|cpo|cio|president|managing\s+partner|"
    r"general\s+manager|country\s+manager|managing\s+director|executive\s+director)\b"
    r"|部長|本部長|执行董事|总监")
# Manager titles that name an individual-contributor role, not a people manager.
_IC_MANAGER = re.compile(
    r"\b(?:product|project|program(?:me)?|account|key\s+account|territory|community|social\s+media|campaign|"
    r"case|content|relationship|partner(?:ship)?s?|success|customer\s+success|brand|channel|category|"
    r"marketing|event|events|portfolio|property|asset|wealth|client|technical\s+program|"
    r"technical\s+account|implementation|onboarding|release|delivery|crm|seo|growth|"
    r"revenue|sales|territory\s+sales|business\s+development|area\s+sales)\s+manager\b")
_MANAGER = re.compile(
    r"\b(?:manager|managers|mgr|management\s+lead|engineering\s+manager|supervisor|superintendent|foreman|"
    r"gerente|leiter\w*|teamleiter\w*|jefe|jefa|responsable|capo|kierownik\w*|vadov\w*|chef\s+d['e ]\w+)\b|(?<!プロダクト )(?<!プロダクト)マネージャー|经理|課長")
_LEAD_STAFF = re.compile(
    r"\b(?:lead|leader|lider|tech\s+lead|team\s+lead|principal|distinguished|architect|"
    r"staff\s+(?:[a-z0-9./&+-]+\s+){0,3}?(?:engineer|engineering|sde|swe|scientist|developer|programmer|"
    r"architect|researcher|analyst|designer|data)\w*|fellow(?!ship))\b|リード|主任")
_NOT_LEAD = re.compile(r"\blead\s+(?:generation|gen|qualification)\b|\bpre-?sales\s+lead\b")
_SENIOR = re.compile(
    r"\b(?:senior|sr\.?|snr|expert|"
    r"(?:5|[6-9]|\d{2,})\s*\+\s*(?:years?|yrs?)|(?:5|[6-9])\s*(?:-|to)\s*\d{1,2}\s*(?:years?|yrs?)|"
    r"level\s*[- ]?\s*(?:3|4|5|iii|iv)|l[3-6])\b|シニア|高级|資深")
_MID = re.compile(
    r"\b(?:experienced|seasoned|mid(?:dle)?[\s-]?level|mid[\s-]?senior|medior|intermediate(?!\s+care)|"
    r"(?:2|3|4)\s*\+\s*(?:years?|yrs?)|(?:1|2|3)\s*(?:-|to)\s*[3-5]\s*(?:years?|yrs?)|"
    r"level\s*[- ]?\s*(?:2|ii)|l2|mid)\b|中堅")
_ASSOCIATE = re.compile(r"\bassociate\b")
_ASSOCIATE_HIGH = re.compile(
    r"\bassociate\s+(?:director|vice\s+president|vp|principal|partner|general\s+counsel|professor|dean|"
    r"manager|head|chief)\b|\bsenior\s+associate\b")


def _intern_title(raw: str) -> bool:
    """An internship word other than trainee/apprentice (those are early jobs)."""
    t = fold(raw)
    t = re.sub(r"\b(?:trainees?|traineeships?|apprentices?|apprenticeships?)\b", " ", t)
    return filters.is_internship_title(t)


def _grade(t: str) -> Optional[int]:
    m = _GRADE.search(t)
    if not m:
        return None
    vals = [g for g in m.groups() if g]
    nums = [_ROMAN[g] if g in _ROMAN else int(g) for g in vals]
    return min(nums)  # "Specialist 3 OR 4" -> 3


def level_of(title: Optional[str], *, internship: bool = False, employment_type: Optional[str] = None,
             experience_min: Any = None, stage: Optional[str] = None,
             board_level: Optional[str] = None) -> Optional[str]:
    """One level, or None. ``internship``: the row is an internship (board flag or
    the sweep's internship verdict). ``board_level``: the adapter's level
    (``jobmeta.detect_level``: intern/new_grad/entry/junior, from title words or the
    board's own seniority field). ``stage``: the sweep's resolved stage
    (early/senior/unknown, title + description). ``experience_min``: the minimum
    years the description states. Title words decide first; the description only
    fills a title that says nothing."""
    t = fold(title)
    if _intern_title(title or "") or jobmeta.norm_employment_type(employment_type) == "internship":
        return "intern"
    if _ENTRY_STRONG.search(t) and not _SENIOR.search(t):
        return "entry"
    grade = _grade(t)
    if _DIRECTOR.search(t):
        return "director_plus"
    if _MANAGER.search(t) and not _IC_MANAGER.search(t):
        return "manager"
    if _LEAD_STAFF.search(t) and not _NOT_LEAD.search(t):
        return "lead_staff"
    if _SENIOR.search(t) or (grade is not None and grade >= 3):
        return "senior"
    if _MID.search(t) and not re.search(r"\bmid[\s-]?(?:market|enterprise|size|sized|west|western|atlantic|south|north|east|america|shift|day|week|year|career|term|night|range|cap|level\s+management)\b", t):
        return "mid"
    if grade == 2:
        return "mid"
    if grade == 1:
        return "entry"
    if _ASSOCIATE.search(t) and not _ASSOCIATE_HIGH.search(t):
        return "entry"
    if internship or board_level == "intern":
        # A trainee/apprentice title already returned entry above.
        return "intern"
    if board_level in ("new_grad", "entry", "junior"):
        return "entry"
    exp = _number(experience_min)
    if exp is not None:
        return "entry" if exp <= 1 else "mid" if exp < 5 else "senior"
    if stage == "early":
        return "entry"
    if stage == "senior":
        return "senior"
    return None


def _number(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f >= 0 else None


# --------------------------------------------------------------------------- #
# Workplace
# --------------------------------------------------------------------------- #
_HYBRID = re.compile(r"\b(?:hybrid|hybride|hibrido|ibrido|hybrid\w*)\b|ハイブリッド|混合办公")
_REMOTE = re.compile(
    r"\b(?:remote|remotely|fully\s+remote|work\s+from\s+home|wfh|work\s+from\s+anywhere|anywhere|"
    r"home\s*-?\s*office|homeoffice|telework\w*|telecommut\w*|teletrabajo|remoto|remota|teletravail|"
    r"a\s+distance|distanciel|mobiles\s+arbeiten|virtual)\b|リモート|在宅|遠隔|遙距|远程")
# "Remote" as part of a role or tool name, not a work arrangement.
_NOT_REMOTE = re.compile(
    r"\bhybrid\s+(?:cloud|vehicles?|electric|powertrain|it|infrastructure|systems?|bonds?|securities|integration)\b|"
    r"\bremote\s+(?:sensing|pilot|pilots|control|operations\s+cent\w+|monitoring\s+technician|"
    r"patient\s+monitoring|access\s+(?:engineer|specialist)|support\s+engineer\s+for)\b")
_ONSITE = re.compile(
    r"\b(?:on\s*-?\s*site|onsite|in\s*-?\s*office|in\s*-?\s*person|office\s*-?\s*based|work\s+from\s+office|wfo|"
    r"presencial|vor\s+ort|sur\s+site|en\s+presentiel|in\s+sede)\b|出社|常驻")


def workplace_of(location: Optional[str], title: Optional[str] = None, structured: Any = None) -> Optional[str]:
    """The board's structured value first (``jobmeta.norm_workplace``), then an
    explicit word in the location, then in the title. Hybrid beats remote beats
    onsite when one text names several ("Remote or hybrid"). None otherwise."""
    found = jobmeta.norm_workplace(structured) if structured not in (None, "", False) else None
    if found:
        return found
    for text in (location, title):
        t = fold(text)
        if not t:
            continue
        t = _NOT_REMOTE.sub(" ", t)
        if _HYBRID.search(t):
            return "hybrid"
        if _REMOTE.search(t):
            return "remote"
        if _ONSITE.search(t):
            return "onsite"
    return None


# --------------------------------------------------------------------------- #
# City
# --------------------------------------------------------------------------- #
# India: the sweep's own alias table (core.quality.CITY_ALIASES), plus the NCR
# satellites it lacks. Global: major hiring cities with local spellings.
_INDIA_EXTRA = {
    "ghaziabad": "Ghaziabad", "faridabad": "Faridabad", "navi mumbai": "Navi Mumbai",
    "new delhi": "New Delhi", "delhi ncr": "Delhi-NCR", "ncr": "Delhi-NCR", "bengaluru urban": "Bengaluru",
    "greater noida": "Noida", "hyderabad/secunderabad": "Hyderabad", "gandhinagar": "Gandhinagar",
    "gift city": "Gandhinagar", "visakhapatnam": "Visakhapatnam", "bhubaneshwar": "Bhubaneswar",
    "poona": "Pune", "pondicherry": "Puducherry", "puducherry": "Puducherry", "hubli": "Hubballi",
    "hubballi": "Hubballi", "allahabad": "Prayagraj", "prayagraj": "Prayagraj",
}
# Aliases that are ambiguous outside India's location strings (airport codes, short forms).
_INDIA_SKIP = {"maa", "anand", "matar", "poicha", "verna", "ghatkesar", "andheri", "dombivli"}
_GLOBAL = {
    "US": {"new york": "New York", "new york city": "New York", "nyc": "New York", "manhattan": "New York",
           "brooklyn": "New York", "san francisco": "San Francisco", "sf bay area": "San Francisco",
           "seattle": "Seattle", "boston": "Boston", "cambridge, ma": "Cambridge", "austin": "Austin",
           "los angeles": "Los Angeles", "chicago": "Chicago", "washington, dc": "Washington DC",
           "washington dc": "Washington DC", "washington d.c.": "Washington DC", "atlanta": "Atlanta",
           "denver": "Denver", "dallas": "Dallas", "houston": "Houston", "san jose": "San Jose",
           "mountain view": "Mountain View", "palo alto": "Palo Alto", "sunnyvale": "Sunnyvale",
           "santa clara": "Santa Clara", "menlo park": "Menlo Park", "redmond": "Redmond",
           "san diego": "San Diego", "pittsburgh": "Pittsburgh", "philadelphia": "Philadelphia",
           "miami": "Miami", "phoenix": "Phoenix", "raleigh": "Raleigh", "charlotte": "Charlotte",
           "salt lake city": "Salt Lake City", "minneapolis": "Minneapolis", "detroit": "Detroit",
           "foster city": "Foster City", "san mateo": "San Mateo", "irvine": "Irvine", "nashville": "Nashville"},
    "GB": {"london": "London", "manchester": "Manchester", "edinburgh": "Edinburgh", "cambridge, uk": "Cambridge",
           "oxford": "Oxford", "bristol": "Bristol", "birmingham, uk": "Birmingham", "glasgow": "Glasgow",
           "leeds": "Leeds", "belfast": "Belfast"},
    "IE": {"dublin": "Dublin", "cork": "Cork"},
    "DE": {"berlin": "Berlin", "munich": "Munich", "munchen": "Munich", "hamburg": "Hamburg",
           "frankfurt": "Frankfurt", "cologne": "Cologne", "koln": "Cologne", "stuttgart": "Stuttgart",
           "dusseldorf": "Dusseldorf", "walldorf": "Walldorf"},
    "FR": {"paris": "Paris", "lyon": "Lyon", "toulouse": "Toulouse", "bordeaux": "Bordeaux", "grenoble": "Grenoble",
           "marseille": "Marseille"},
    "NL": {"amsterdam": "Amsterdam", "rotterdam": "Rotterdam", "eindhoven": "Eindhoven", "utrecht": "Utrecht",
           "the hague": "The Hague"},
    "CH": {"zurich": "Zurich", "geneva": "Geneva", "geneve": "Geneva", "lausanne": "Lausanne", "basel": "Basel"},
    "ES": {"madrid": "Madrid", "barcelona": "Barcelona", "valencia, spain": "Valencia"},
    "IT": {"milan": "Milan", "milano": "Milan", "rome": "Rome", "roma": "Rome", "turin": "Turin", "torino": "Turin"},
    "PT": {"lisbon": "Lisbon", "lisboa": "Lisbon", "porto": "Porto"},
    "SE": {"stockholm": "Stockholm", "gothenburg": "Gothenburg", "goteborg": "Gothenburg"},
    "DK": {"copenhagen": "Copenhagen", "kobenhavn": "Copenhagen"},
    "NO": {"oslo": "Oslo"}, "FI": {"helsinki": "Helsinki"},
    "PL": {"warsaw": "Warsaw", "warszawa": "Warsaw", "krakow": "Krakow", "wroclaw": "Wroclaw"},
    "CZ": {"prague": "Prague", "praha": "Prague", "brno": "Brno"},
    "AT": {"vienna": "Vienna", "wien": "Vienna"}, "BE": {"brussels": "Brussels", "bruxelles": "Brussels"},
    "GR": {"athens": "Athens", "thessaloniki": "Thessaloniki"},
    "IL": {"tel aviv": "Tel Aviv", "haifa": "Haifa", "jerusalem": "Jerusalem"},
    "AE": {"dubai": "Dubai", "abu dhabi": "Abu Dhabi"}, "SA": {"riyadh": "Riyadh", "jeddah": "Jeddah"},
    "SG": {"singapore": "Singapore"}, "HK": {"hong kong": "Hong Kong"},
    "JP": {"tokyo": "Tokyo", "osaka": "Osaka", "kyoto": "Kyoto", "東京": "Tokyo", "大阪": "Osaka"},
    "KR": {"seoul": "Seoul", "pangyo": "Seongnam", "seongnam": "Seongnam"},
    "CN": {"beijing": "Beijing", "shanghai": "Shanghai", "shenzhen": "Shenzhen", "guangzhou": "Guangzhou",
           "hangzhou": "Hangzhou", "dalian": "Dalian", "北京": "Beijing", "上海": "Shanghai", "深圳": "Shenzhen"},
    "TW": {"taipei": "Taipei", "hsinchu": "Hsinchu"},
    "AU": {"sydney": "Sydney", "melbourne": "Melbourne", "brisbane": "Brisbane", "perth": "Perth"},
    "NZ": {"auckland": "Auckland", "wellington": "Wellington"},
    "CA": {"toronto": "Toronto", "vancouver": "Vancouver", "montreal": "Montreal", "ottawa": "Ottawa",
           "waterloo": "Waterloo", "calgary": "Calgary"},
    "BR": {"sao paulo": "Sao Paulo", "rio de janeiro": "Rio de Janeiro", "campinas": "Campinas"},
    "MX": {"mexico city": "Mexico City", "ciudad de mexico": "Mexico City", "cdmx": "Mexico City",
           "guadalajara": "Guadalajara", "monterrey": "Monterrey"},
    "AR": {"buenos aires": "Buenos Aires"}, "CO": {"bogota": "Bogota", "medellin": "Medellin"},
    "CL": {"santiago": "Santiago"}, "PH": {"manila": "Manila", "makati": "Makati", "cebu": "Cebu"},
    "MY": {"kuala lumpur": "Kuala Lumpur", "penang": "Penang"}, "TH": {"bangkok": "Bangkok"},
    "ID": {"jakarta": "Jakarta"}, "VN": {"ho chi minh city": "Ho Chi Minh City", "hanoi": "Hanoi"},
    "PK": {"karachi": "Karachi", "lahore": "Lahore", "islamabad": "Islamabad"},
    "BD": {"dhaka": "Dhaka"}, "LK": {"colombo": "Colombo"}, "NP": {"kathmandu": "Kathmandu"},
    "NG": {"lagos": "Lagos"}, "KE": {"nairobi": "Nairobi"}, "ZA": {"cape town": "Cape Town", "johannesburg": "Johannesburg"},
    "EG": {"cairo": "Cairo"}, "TR": {"istanbul": "Istanbul"},
}
_CITY: Dict[str, Tuple[str, str]] = {}
for _alias, _name in list(quality.CITY_ALIASES.items()) + list(_INDIA_EXTRA.items()):
    if _alias not in _INDIA_SKIP:
        _CITY[fold(_alias)] = (_name, "IN")
for _cc, _names in _GLOBAL.items():
    for _alias, _name in _names.items():
        _CITY.setdefault(fold(_alias), (_name, _cc))
_REGION_ONLY = {"Delhi-NCR"}  # named only when no specific city is named
_CITY_RE = re.compile(
    "|".join(r"(?<![\w])" + re.escape(a) + r"(?![\w])" for a in sorted(_CITY, key=len, reverse=True)))
# "New York" the state, "Washington" the state, "Georgia" the country: not cities here.
_STATE_CONTEXT = re.compile(r"\bnew\s+york\s+state\b|\bstate\s+of\s+new\s+york\b")


def city_of(location: Optional[str], country: Optional[str] = None) -> Optional[str]:
    """The first known city named in the location (a region such as Delhi-NCR only
    when nothing more specific is named); else a US town written the US way
    ("Lubbock, TX", "TX - Crowley", "Boise, Idaho"). Dropped when its country is not the row's."""
    t = fold(location)
    if not t or _STATE_CONTEXT.search(t):
        return None
    region = None
    cc = (country or "").upper() or None
    for m in _CITY_RE.finditer(t):
        name, ccity = _CITY[m.group(0)]
        if cc and ccity != cc:
            continue
        if name in _REGION_ONLY:
            region = region or name
            continue
        return name
    if region or (cc and cc != "US"):
        return region
    return _us_town(str(location or ""))


# A US town is only read from the two shapes US boards write, on the location's
# first segment: "Town, ST" / "Town, State" and "ST - Town". The town must be
# plain words (no digits, no "Locations", no campus/base/remote words).
_US_CODES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
             "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC").split()
_US_STATE_NAMES = {s.title() for s in filters.US_STATES}
_TOWN = r"([A-Z][A-Za-z.'\-]+(?: [A-Z][A-Za-z.'\-]+){0,2})"
_US_TOWN_RE = (
    re.compile(r"^\s*" + _TOWN + r",\s*(" + "|".join(_US_CODES) + r")\b(?:\s*,?\s*(?:US|USA|United States(?: of America)?))?\s*(?:[;|]|$)"),
    re.compile(r"^\s*" + _TOWN + r",\s*(" + "|".join(sorted(_US_STATE_NAMES, key=len, reverse=True)) + r")(?:\s*,\s*(?:US|USA|United States(?: of America)?))?\s*(?:[;|]|$)"),
    re.compile(r"^\s*(" + "|".join(_US_CODES) + r")\s+-\s+" + _TOWN + r"\s*$"),
)
_NOT_TOWN = re.compile(r"(?i)\b(?:remote|hybrid|locations?|campus|base|afb|county|area|region|state|virtual|"
                       r"united|states|nationwide|multiple|various|anywhere|hq|office|university|college)\b")


def _us_town(raw: str) -> Optional[str]:
    first = re.split(r"[;|•]| / ", raw)[0]
    for i, rx in enumerate(_US_TOWN_RE):
        m = rx.match(first)
        if not m:
            continue
        town = m.group(2) if i == 2 else m.group(1)
        if town in _US_STATE_NAMES or _NOT_TOWN.search(town) or town.upper() in _US_CODES:
            return None
        return " ".join(w[:1].upper() + w[1:] for w in town.split())
    return None


# --------------------------------------------------------------------------- #
# One row
# --------------------------------------------------------------------------- #
def facts(row: dict, country: Optional[str] = None, record_type: Optional[str] = None) -> Dict[str, Optional[str]]:
    """{family, level, workplace, city} for one job or internship lake row.
    ``country``: the row's served ISO-2 country (guards the city).
    ``record_type``: ``internship`` when the row is served as an internship."""
    title = row.get("title") or ""
    internship = record_type == "internship" or row.get("is_internship") is True
    return {
        "family": family_of(title, row.get("team") or row.get("department")),
        "level": level_of(title, internship=internship, employment_type=row.get("employment_type"),
                          experience_min=row.get("experience_min"), stage=row.get("stage_resolved"),
                          board_level=row.get("level")),
        "workplace": workplace_of(row.get("location"), title, row.get("workplace")),
        "city": city_of(row.get("location"), country),
    }
