"""Role facts for job and internship postings: family, level, workplace, city.

Pure and deterministic (no network, no AI). Everything is read from the posting's
own title, location and the structured fields its board gave (department, remote
flag, employment type, the sweep's description-based experience reading).
Unknown is a valid answer: a fact is only set when a rule names it, never guessed.

``facts(row)`` is the one entry point the D1 projection uses (``pipeline.rowshape``).

* ``family``: one of ``FAMILIES`` (``other`` when no rule matches). Only
  ``TECH_FAMILIES`` (and ``other``) are served; internships of every family are too (``served_family``).
* ``country_of``: an ISO-2 country from the location text (rowshape uses it
  when the sweep's US/India bucket names none).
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
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import filters, jobmeta, occupations, quality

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
# Owner decisions 2026-12-13 and 2026-12-22: full-time jobs are tech-only; internships are
# served in every family (``served_family``). A row whose
# family is outside this set stays in the lake but is not served (D1, API, site);
# ``other`` (no family named) is still served, so a missed tech title is never hidden.
# Reversible: widen this set (or drop the gate in publish_supabase.is_serving).
TECH_FAMILIES = frozenset((
    "sde_backend", "sde_frontend", "sde_fullstack", "sde_general", "mobile",
    "ml_ai", "data_science", "data_engineering", "data_analytics",
    "devops_sre_cloud", "security", "qa_testing", "embedded_hardware", "it_support",
    "product_management", "design", "research_science", "core_engineering",
))
UNKNOWN_FAMILY = "other"
LEVELS = ("intern", "entry", "mid", "senior", "lead_staff", "manager", "director_plus")
# Levels above mid: never an early-career job.
SENIOR_LEVELS = ("senior", "lead_staff", "manager", "director_plus")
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
# "developer" after these words develops something other than software (food, courses, donors, land).
_NOT_CODE = "".join(r"(?<!\b%s\s)" % w for w in (
    "food", "recipe", "formulation", "fragrance", "color", "colour", "materials", "course", "courseware", "curriculum",
    "training", "learning", "instructional", "relationship", "market", "land", "property", "estate", "franchise"))
_FAMILY_RULES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    # --- 0. other work that carries a tech word -----------------------------
    # Narrow forms only: a word such as "lab", "testing", "front end", "swift" or "AI" alone does not
    # make a shop, trade, care or desk job a tech one.
    ("healthcare", _rx(
        r"telemetry\s+(?:monitor\w*\s+)?tech\w*|(?:medical|clinical)\s+lab(?:oratory)?\s+(?:scientist|technologist|technician|"
        r"assistant|associate|specialist)|x-?ray\s+technologist|technician[\s.-]+(?:medical\s+)?laboratory|clinical\s+laboratory|lab\s+assistant(?=.*\b(?:histology|specimen|analytical))")),
    ("healthcare", re.compile(
        # Bench work of a life-science lab; never when the title names computing or electronics.
        r"^(?!.*\b(?:software|computer|computing|data|electronics?|hardware|robot\w*|semiconductor|photonics?|optic\w*|"
        r"engineer\w*|ai|ml|informatics?|bioinformatic\w*|statistic\w*)\b)(?=.*\b(?:biolog\w*|genetics?|biochem\w*|"
        r"chemistry|medicine|medical|clinical|patholog\w*|immunolog\w*|neuro\w*|cancer|oncolog\w*|cardiolog\w*|"
        r"animal|plant|entomolog\w*|microbiolog\w*|nursing|agricultur\w*|genomics?|surgery|orthop\w*|histology|toxicology|specimen)\b)"
        r".*\b(?:lab(?:oratory)?|research)\s+(?:specialist|technician|technologist|assistant|coordinator|administrator)\b|\blab(?:oratory)?\s+assistant\b.*\b(?:histology|toxicology|specimen)\b")),
    ("healthcare", _rx(r"clinical\s+research\s+(?:associate|coordinator|administrator|assistant)|"
                       r"lab(?:oratory)?\s+specialist(?=.*\b(?:biochem\w*|genetics?|biolog\w*))")),
    ("skilled_trades", _rx(
        r"freezer\s+operator|special\s+inspector|quality\s+assurance\s+inspectors|materials?\s+testing\s+tech\w*|truck\s+driver|kfz-?\s*mechatroniker\w*|(?:construction|material\w*|emissions|field)[\s-]+testing\s+"
        r"(?:\w+\s+)?(?:technician|lead|leader)|field[\s-]testing\s+lead|emissions\s+testing|electrical\s+testing\s+technician|"
        r"hvac\s+tester|(?:qa|qc|qa\s*/\s*qc|quality\s+(?:assurance|control))\s+inspector|civil\s+craft\s+\w+")),
    # Buildings, plants and roads are engineered; a chip plant's front end is a production line; soil and
    # concrete are tested in a lab. None of these is product design, front-end code or software testing.
    ("core_engineering", _rx(
        r"(?<!dram )(?<!pcb )(?<!analog )(?<!layout )(?:architectural|civil(?:\s+(?:3d|cad|engineering))?|electrical|mechanical|structural|structural\s+revit|piping|p&id|"
        r"(?:fire|life)\s+(?:protection|safety)|transportation|highways?|roadway|bridge|rail|track|substation|"
        r"landscape|hvac|plumbing|cad|telecom\s+network)\s+design(?:er)?s?\b(?!.*\b(?:pcb|ecad|asic|chip|silicon|environment|embedded)\b)|"
        r"design\s+manager\w*\W+(?:\w+\W+){0,3}(?:water|wastewater|wind|renewables|rail|highways|data\s+cent(?:er|re)s?)|"
        r"(?:construction\s+)?materials?\s+testing|testing\W+(?:and|&|/)?\s*(?:commission\w*|adjusting)|non-?destructive\s+testing|"
        r"front[\s-]?end\s+(?:cpie|central|manufacturing|materials|inbound|capital|expansion)")),
    ("hospitality_retail", _rx(r"food\s+safety")),
    ("hospitality_retail", _rx(r"floral\s+designer|optical\s+(?:associate|manager)|hardware\s+(?:clerk|associate)")),
    ("hospitality_retail", re.compile(
        # A shop's front end (the tills), written as two words and naming no web work.
        r"^(?!.*\b(?:developers?|engineers?|engineering|development|web|software|react\w*|angular|vue|javascript|ui|tech\w*|"
        r"architect)\b)(?=.*\bfront[\s-]end\b)(?=.*\b(?:manager|supervisor|associates?|clerk|leader|department|dept|entry\s+level|"
        r"person|cashier|coordinator|planning|checkout|bagger)\b)")),
    ("finance", _rx(r"cyber\s+broker|wholesale\s+product\s+specialist|regulatory\s+business\s+analyst|finance\s+project\s+team")),
    ("operations", _rx(
        r"physical\s+security(?!.*engineer)|(?:staff\s+)?buyer[\s,]+(?:for\s+)?(?:pcb|power\s+electronics)\S*|category\s+management[\s,-]+it|"
        r"(?:environment\w*[\s,]+)?health[\s,]*(?:and|&)\s*safety\s+(?:\(ehs\)\s+)?(?:advisor|officer|coordinator|specialist)")),
    ("sales", re.compile(
        r"^(?!.*\b(?:engineer\w*|developer|scientist|architect)\b).*\b(?:sales\s+representative|"
        r"business\s+development\s+manager|account\s+executive)\b.*\b(?:data|ai|artificial\s+intelligence|cloud|cyber\w*|security)\b|"
        r"^(?!.*\b(?:engineer\w*|developer|scientist|architect)\b).*\b(?:data|ai|cloud|cyber\w*)\b.*\b"
        r"(?:sales\s+representative|account\s+executive)\b")),
    ("marketing_growth", _rx(r"brand\s+ambassador")),
    ("content", re.compile(
        # Task work teaching a model a language or a profession: no tech role named.
        r"^(?!.*\b(?:developers?|engineers?|data|computer|software|database|machine\s+learning)\b).*(?:\b(?:fluent\s+speakers?|graduates?|"
        r"accountants?|experts?)\b.*\bai\s+training\b|\bai\s+research\s+participants?\b|\bresidents\s*-\s*ai\s+trainers\b|\bpsychometrician\b.*\bai\s+training\b|\bdata\s+contributor\b.*\bai\b)")),
    ("core_engineering", _rx(r"low[\s-]+observab\w*")),
    # --- 1. compound role nouns that name the job outright -------------------
    ("security", _rx(
        r"cyber\s*-?\s*security|cyber\w*|infosec|security\s+research\w*|sicurezza\s+informatica|securite\s+informatique|ciberseguridad|seguridad\s+informatica|"
        r"network\s+(?:defen[cs]e|exploitation)|identity\s+(?:(?:and|&)\s+)?access\s+management|information\s+security|information\s+protection|"
        r"appsec|application\s+security|information\s+assurance|analyst,?\s+(?:cyber\s+)?security|product\s+security|cloud\s+security|network\s+security|"
        r"security\s+(?:engineer\w*|analyst|architect|researcher|scientist|operations|specialist|consultant|"
        r"software|developer|automation)|"
        r"penetration\s+test\w*|pen\s*tester|red\s+team|blue\s+team|soc\s+analyst|threat\s+\w+|malware|"
        r"vulnerability|security\s+(?:control|assessor|compliance)|detection\s+(?:and|&)\s+response|identity\s+(?:and|&)\s+access|iam\s+engineer|"
        r"devsecops|ciso|edr|xdr|siem|soar|data\s+(?:loss\s+)?protection\s+engineer\w*|ai\s+security|security\s+engineering",
        r"セキュリティ|信息安全|网络安全")),
    ("devops_sre_cloud", _rx(r"site\s+reliab\w*|sre|devops|dev\s+ops")),
    ("finance", _rx(r"credit\s+(?:analyst|risk|officer|underwrit\w*)|market\s+risk|risk\s+associate|financial\s+(?:reporting|analyst|planning|controller)|"
                    r"pricing\s+(?:specialist|analyst)|insurance\s+(?:advisor|agent|broker)")),
    ("it_support", _rx(r"it\s+asset|it\s+support|help\s*desk|service\s+desk|desktop\s+support|collaboration\s+platforms?|pc\s+(?:network\s+)?support|network\s+support|"
                       r"sap\s+[\w\s]{0,30}administrator|m365|office\s+365\s+administrator")),
    ("data_science", _rx(
        r"data\s+scien\w+|decision\s+scien\w+|statistician|biostatistic\w*|bioinformati\w*|computational\s+biolog\w*|"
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
        r"litigation|ethics|data\s+protection\s+(?:officer|counsel|lead|manager|specialist|analyst)|compliance\s+(?:partner|manager|specialist|analyst)|compliance\s+(?:officer|counsel)|company\s+secretary|privacy\s+(?:counsel|officer)|dpo|"
        r"abogad[oa]|avvocat[oa]|avocat\w*|rechtsanwalt\w*|anwalt\w*|juriste|"
        r"contracts?\s+(?:manager|specialist|administrator)|pqe",
        r"法務|弁護士|律师")),
    ("hr_people", _rx(
        r"recruit\w*|recrut\w*|reclut\w*|talent\s+(?:acquisition|partner|sourc\w+|management)|sourcer|headhunt\w*|"
        r"hr|hrbp|human\s+resources?|people\s+(?:partner|operations|ops|team|business\s+partner|experience)|people\s+(?:&|and)\s+(?:workplace|culture)|"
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
        r"health\s+information\s+(?:specialist|technician|clerk|coordinator|associate|management|representative)|"
        r"medical\s+records?|release\s+of\s+information|medical\s+coder|coding\s+specialist|"
        r"social\s+work\w*|msw|community\s+health|care\s+management|case\s+manager|dermatolog\w*|surgical|histotech\w*|clinical\s+provider|healthcare\s+assistant|pca|home\s+health|hospice|clinic\s+(?:assistant|manager)|medical\s+examiner|"
        r"bcba|behavio(?:u)?r\s+analyst|intensivist|internal\s+medicine|primary\s+care\s+(?:provider|physician|doctor)|pcp|endocrinologist|neurologist|urologist|cardiologist|nephrologist|"
        r"gastroenterologist|cytotech\w*|pharmacien\w*|dialys\w*|behavio(?:u)?ral\s+health|mflc|care\s+partner|"
        r"(?:mri|ct|ultrasound|mammography|vascular|cardiovascular|echocardiography|nuclear\s+medicine|special\s+procedures|"
        r"cytogenetic\w*|cytology|histology|polysomnographic|eeg|interventional|radiologic\w*|surgical|medical)\s+technologist|"
        r"krankenpfleg\w*|pflege\w*|\w*arzt|\w*arztin|sestra|enfermer[oa]|infirmi\w*|medico|sjukskoterska|"
        r"forskningssjukskoterska|apotheker\w*|zahnarzt\w*",
        r"看護|医師|薬剤師|醫療|医疗|护士")),
    ("education", _rx(
        r"teacher|teaching|instructional\s+design\w*|tutor|instructor|lecturer|professor|faculty|educator|preschool|kindergarten|"
        r"(?:sports?|basketball|football|soccer|swim\w*|tennis|fitness|youth|instructional|academic|life|lifestyle|career)\s+coach|"
        r"coach|academic\s+counsel(?:l)?or|camp\s+counsel(?:l)?or|student\s+(?:life|success|affairs)|"
        r"curriculum|school\s+(?:counsel\w*|psycholog\w*)|special\s+education|intervention\s+specialist|after\s*-?\s*school|iep|admissions\s+counsel\w*|"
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
        r"sales(?!force)\w*|telesales|wholesaler\w*|kam|promotor\w*|promoter|account\s+(?:representative|specialist|manger)|venta|vendita|venditor\w*|"
        r"\w*pharmaceutical\s+rep\w*|medical\s+rep(?:resentative)?|on\s+premise\s+representative|πωλησ\w*|vendas|handelsvertreter\w*|project\s+developer|business\s+developer|account\s+executive|ae|sdr|bdr|business\s+development|biz\s*dev|bd\s+(?:executive|manager|associate)|"
        r"presales|pre-?sales|solutions?\s+(?:consultant|specialist)|sales\s+engineer|"
        r"inside\s+sales|lead\s+generation|key\s+account\w*|territory\s+manager|channel\s+partner\w*|"
        r"partnerships?\s+(?:manager|lead|associate|executive)|go[\s-]?to[\s-]?market|gtm|revenue\s+(?:associate|representative)|"
        r"loan\s+officer|mortgage\s+(?:loan\s+)?(?:originator|advisor|consultant)|insurance\s+agent|"
        r"vendedor\w*|vendeur\w*|comercial\w*|commercial|ventas|ventes|vertrieb\w*|verkauf\w*|"
        r"ejecutivo\s+de\s+cuentas|account\s+manager\s+sales|salesperson",
        r"(?<!非)営業|プリセールス|销售|銷售|医药代表")),
    ("marketing_growth", _rx(
        r"marketing|marketer|growth|market\s+research|community\s+(?:relations|impact)|"
        r"donor\s+(?:relations|engagement|stewardship|services)|fundrais\w*|philanthrop\w*|major\s+gifts?|"
        r"(?:annual|planned)\s+giving|retail\s+media|media\s+relations|spokes\w+|events?\s+(?:specialist|manager|coordinator|associate|lead)|seo|sem|ppc|performance\s+marketing|brand\s+(?:manager|strategist|marketing|associate)|"
        r"social\s+media|community\s+(?:manager|specialist|lead|associate)|(?:corporate|internal|external|marketing)\s+communications?|communications?\s+(?:manager|specialist|associate|intern|lead|director|officer|coordinator|executive|advisor)|public\s+relations|pr\s+(?:manager|specialist|executive)|"
        r"influencer|affiliate|demand\s+generation|lifecycle|crm\s+(?:manager|specialist|executive)|events?\s+(?:manager|coordinator|marketing)|"
        r"media\s+(?:buyer|planner)|advertising|campaign",
        r"マーケティング|广报|市场营销|广告|投放")),
    ("content", _rx(
        r"copywriter|copy\s+writer|writer|editor|editorial|content|journalist|reporter|translator|translation|"
        r"interpret\w*|locali[sz]ation(?!\s+(?:and|&)\s+mapping)|videograph\w*|subtitl\w*|proofread\w*|transcri\w*|technical\s+writ\w*|"
        r"documentation\s+(?:engineer|specialist)|video\s+editor|monteur\w*\s+video|podcast|periodist\w*|photograph\w*|linguist\w*|caption\w*|note\s*-?\s*taker|newsroom|news\s+(?:curator|anchor|desk)|"
        r"(?:video|content|creative|music|audio|executive|integrated|news|tv|film|experiential|social|ads?)\s+producer|redacteur\w*|redactor\w*|traduct\w*|ubersetzer\w*",
        r"ライター|編集|翻訳|转录|轉錄|翻译")),
    ("design", _rx(
        r"\w*designer\w*|ux|ui\s*/?\s*ux|ui\s+design\w*|user\s+experience|user\s+interface|interaction\s+design|"
        r"visual\s+design|graphic|illustrat\w*|art\s+director|creative\s+director|animator|motion\s+design\w*|"
        r"3d\s+artist|concept\s+artist|artist|ux\s+research\w*|design\s+(?:lead|manager|director|system\w*)|"
        r"interior\s+(?:decorator|design\w*)|disenador\w*|designer\w*|gestalter\w*|diseno",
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
        r"(?:claims?|fraud|aml|kyc|credit|mortgage|loan|lending|escrow|collections?)\s+(?:[\w&]+\s+){0,2}?(?:analyst|specialist|officer|"
        r"representative|rep|associate|handler|adjuster|processor|examiner|checker|technician|agent|advisor|administrat\w*|"
        r"support|consultant|investigator|underwriter|estimator|coordinator|clerk|reviewer|servic\w*|operations)|"
        r"\w*adjuster|apprais\w*|capital\s+markets\s+(?:analyst|specialist|associate)|teller|revenue\s+recognition|"
        r"revenue\s+(?:quality|assurance|integrity|cycle|accounting|audit|management|operations)|souscript\w*|cash\s+(?:application|control|management)|"
        r"buchhalt\w*|contabl\w*|contador\w*|comptab\w*|finanz\w*",
        r"経理|財務|会计|财务")),
    ("consulting", _rx(
        r"consult\w*|advisory|corporate\s+strategy|strategy\s+(?:analyst|associate|consultant|manager)|management\s+consult\w*|"
        r"berater\w*|consultor\w*",
        r"コンサルタント|顾问")),
    ("hospitality_retail", _rx(
        r"waiter|waitress|waiter\s*/\s*tress|(?:food|banquet|restaurant|cocktail)\s+server|^server$|bartender|barista|chef(?!\s+de\s+(?:departement|projet|produit|service|equipe|mission))|cook|sous\s+chef|kitchen|culinary|"
        r"housekeep\w*|room\s+attendant|front\s+desk|receptionist|concierge|guest\s+(?:relations|services|experience)|"
        r"host(?:ess)?|hotel|restaurant|retail|store\s+(?:associate|manager|assistant)|shop\s+assistant|cashier|"
        r"beauty\s+(?:consultant|advisor)|merchandis\w*|magasin|outfitter|apparel|stock\s*room|shopper|clothing|porter|attendant|rezeption\w*|(?:bakery|sushi|produce|deli|grocery|meat|seafood|floral|dairy|frozen)\s+(?:foods?\s+)?(?:clerk|associate|manager|team\s+member)|cake\s+decorator|stocker|stocking|store\s+supervisor|shift\s+supervisor|restaurant\s+team\s+member|(?<!dev\s)(?<!agile\s)(?<!project\s)(?<!scrum\s)team\s+member|crew\s+member|sales\s+assistant|stylist|cabin\s+crew|flight\s+attendant|"
        r"camarer[oa]|cocinero|kellner\w*|koch|serveur\w*|cuisinier\w*",
        r"接客|店員|服务员|販売")),
    ("research_science", _rx(
        r"postdoc\w*|\w*laborant\w*|post-?doctoral|geneticist|virolog\w*|research\s+(?:resident|intern\w*|associate|assistant|fellow|scientist|technologist|technician|coordinator|"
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
        r"qa|sqa|quality\s+assurance|software\s+quality|"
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
        r"automotive\s+engineer|cad|drafter|draftsman|drafting|revit|autocad|cae|design\s+engineer|npi|cmp|cleanroom|contamination\s+control|"
        r"environmental\s+(?:engineer|scientist)|geotechnical|surveyor|estimator|site\s+engineer|"
        r"construction\s+(?:engineer|manager)|plant\s+engineer|facilit\w+\s+engineer|factory|"
        r"integration\s+engineer|(?:equipment|nuclear|reliability|installation|commissioning|safety|ehs|hse|transmission|packaging|test|space|systems)\s+engineer\w*|systems\s+engineering|ehs|hse|lidar|flight\s+physics|launch\s+engineer|fuel\s+systems|human\s+factors|"
        r"graduate\s+engineer\s+trainee|get|engineer\s+trainee|"
        r"maschinenbau\w*|konstrukteur\w*|ingenieur\s+(?:mecanique|civil|procede)\w*|ingeniero\s+(?:mecanico|civil|industrial)",
        r"機械設計|生産技術|工艺工程师|机械")),

    # --- 4. remaining non-technical role nouns -------------------------------
    ("skilled_trades", _rx(
        r"(?:stationary|operating|building|locomotive|boiler)\s+engineer\w*|groundskeeper|greenskeeper|meat\s+cutter|butcher|warehouse\w*|"
        r"general\s+lab(?:o|ou)r|craft\s+worker|\w*finisher|woodworker|\w*helper|powder\s+coat\w*|stock\s+handler|montador\w*|monteur\w*|"
        r"montierer\w*|karosseriebauer\w*|helfer\w*|\w*zusteller\w*|\w*zustellung|handyman|janitor\w*|almoxarifado|καθαριστ\w*|εργατοτεχνιτ\w*|"
        r"maintenance\s+(?:specialist|helper|mechanic|lead|supervisor|worker)|repair\s*(?:&|and)\s*maintenance|tool\s*(?:&|and)\s*die|"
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
        r"operations?|ops|supply\s+chain|logisti\w*|approvisionnement|comercio\s+exterior|business\s+support|"
        r"trust\s*(?:&|and)\s*safety|moderator|workplace\s+specialist|value\s+stream|procurement|purchas\w*|buyer|sourcing|planner|planning|"
        r"inventory|order\s+management|fulfil{1,2}ment|supplier\w*|dispatch\w*|scheduler|coordinator|administrat\w*|admin|office\s+manager|"
        r"executive\s+assistant|personal\s+assistant|assistant|clerk|secretary|data\s+entry|back\s+office|"
        r"facilities|workplace\s+(?:manager|experience)|business\s+operations|strategy\s+(?:and|&)\s+operations|"
        r"chief\s+of\s+staff|supervisor|governance|compliance|vendor\s+management|import|export|customs|"
        r"einkauf\w*|logistik\w*|compras|achats",
        r"事務|物流|采购|运营")),
    # --- 5. generic software title (only when no specialty above matched) -----
    ("sde_general", _rx(
        r"software|sde|swe|sde\s*-?\s*(?:i{1,3}|[1-3])|programmer|programming|" + _NOT_CODE + r"developer|coder|"
        r"member\s+of\s+(?:the\s+)?technical\s+staff|mts|founding\s+engineer|product\s+engineer|"
        r"forward[\s-]+deployed\s+(?:\w+\s+)?engineer\w*|applications?\s+(?:engineer\w*|develop\w*)|solutions?\s+(?:engineer\w*|architect\w*)|compiler|sw\s+(?:engineer\w*|develop\w*)|anwendungsentwickl\w*|"
        r"entwickler\w*|softwareentwickl\w*|desarrollador\w*|developpeur\w*|sviluppatore|programador\w*|"
        r"ingeniero\s+de\s+software|ingenieur\s+logiciel|\w*logiciel\w*|engenheiro\s+de\s+software",
        r"ソフトウェア|エンジニア|プログラマ|开发|開発|程序员|软件")),
)

# Weak title signals: a technical word with no role noun the rules above name
# ("Intern, AI Innovation", "IT Intern", "Engineer I", "Ingénieur Conception 3D",
# "Automation Engineer"). Read only after the title's role nouns AND the board's
# department found nothing, so "Data Entry Clerk" stays operations and "AI-Enabled
# Copywriter" stays content. A bare engineering title is core_engineering unless a
# word names a software, data or AI specialty; engineering management alone names none.
_ENG_MANAGEMENT = re.compile(r"\bengineering\s+(?:manager|director|leader|lead)\b|"
                             r"\b(?:director|vp|svp|evp|head|chief)\s+(?:of\s+)?engineering\b")
_WEAK_RULES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("ml_ai", _rx(r"ai|ml|a\.i\.|ki|ia|algorithm\w*|neural|prompt\s+engineer\w*")),
    ("embedded_hardware", _rx(r"robot\w*|gpu|cpu|hbm|mosfet|optic\w*|optique|optronique|laser|radar|signal\s+processing|"
                              r"traitement\s+du\s+signal|5g|vran|microsystem\w*|avionique|servomecan\w*")),
    ("data_analytics", _rx(r"data(?!\s+cent(?:er|re))|datos|donnees|daten|analytics|gis|geospatial|geoint|reporting\s+(?:specialist|analyst)")),
    ("devops_sre_cloud", _rx(r"(?<!talent\s)(?<!provider\s)network(?!\s+company)\w*|storage|virtuali[sz]ation|reseaux?|redes|"
                             r"server\s+administ\w*")),
    ("it_support", _rx(r"it|information\s+(?:systems?|services|technology)|is\s+technology|sap|servicenow|erp|informati\w*|"
                       r"systems?\s+analyst|tech(?:nology)?\s+support")),
    ("sde_general", _rx(r"technology\s+(?:analyst|associate|intern\w*|program\w*|leadership)|"
                        r"digital\s+technology|technology\s*-\s*entry")),
    ("core_engineering", _rx(
        r"\w*engineer\w*|ingenieur\w*|ingenierie|ingenier[oa]s?|ingegner\w*|engenheir[oa]s?|engenharia|inzynier\w*|"
        r"\w*mernok\w*|μηχανικ\w*|engr|simulation|modell?ing|modelisation|automation|automatisation|automatisierung|"
        r"r\s*&\s*d|rnd|cfd|systems?\s+integrat\w*",
        r"工程师|工程師|技术员|研发")),
)

# An application to nothing in particular (talent pool, general or spontaneous application): neither a
# job nor an internship, whatever family its words name. A job about talent pools is still a job.
_APPLICATION_POOL = (
    r"(?:talent\s+(?:network|pool|community)|communaute\s+de\s+talents|(?:banco|bolsa|pool|rede)\s+de\s+talentos|"
    r"vivier\s+de\s+(?:talents|candidats)|talentpool)(?!\s+(?:manager|lead|specialist|coordinator|partner))|"
    r"banco\s+de\s+curriculos|cadastro\s+(?:de\s+)?reserva|candidatura\s+(?:espontanea|spontanea|autocandidatura)|"
    r"autocandidatura|candidature\s+spontanee|initiativbewerbung\w*|open\s+sollicitatie|send\s+us\s+your\s+(?:cv|resume)|"
    r"(?:general|open|spontaneous|unsolicited|speculative)\s+applications?(?:\s+form)?|"
    r"expressions?\s+of\s+interest|job\s+not\s+listed|resume\s+bank|general\s+interest|future\s+potential\s+openings|"
    r"^future\s+opportunities")

# Last, for titles nothing above named (so no classified title ever changes): trades, desks and
# applications that carry no role noun the rules know. Order matters as above.
_FALLBACK_RULES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    # an application to nothing in particular is no job: a talent pool or a board seat
    ("hr_people", _rx(
        _APPLICATION_POOL + r"|talent\s+(?:network|pool|community|development)|communaute\s+de\s+talents|general\s+applications?(?:\s+form)?|"
        r"expressions?\s+of\s+interest|job\s+not\s+listed|board\s+of\s+directors|board\s+(?:member|directorship|seat)|"
        r"non-?executive\s+director|people\s+relations|employee\s+experience|culture\s+(?:and|&)\s+engagement")),
    ("security", _rx(r"enterprise\s+security|security\s+intern\w*")),
    ("research_science", _rx(r"(?<!agricultural\s)(?:research\s+assistants|research\s+associates)")),
    ("healthcare", _rx(
        r"practitioner|hematology|therapists|medecin\w*|mediateur\s+en\s+sante|medical\s+(?:va|assistants)|"
        r"prior\s+authorization|rehabilitation|clinic\s+associate|healthcare\s+careers")),
    ("education", _rx(
        r"extension\s+(?:agent|educator)|4-h|academic\s+advisor|counsell?ors?|admissions?|teachers|lecturers?|"
        r"learning\s+specialist|course\s+assistants|career\s+advisor")),
    ("skilled_trades", _rx(
        r"horticultur\w*|agronom\w*|agricultur\w*|landscap(?:e|ing)\s+(?:specialist|crew|foreman|laborer)|"
        r"captain\s*-?\s*aviation|(?:airline|aircraft|flight)\s+captain|first\s+officer|"
        r"aircraft\s+grooming|(?:yard|cargo|ramp)\s+agent|sanitation|waste\s+disposal|knife|boning|pressperson|"
        r"food\s+processing|(?:distribution|receiving|processing)\s+(?:associate|agent)|production\s+agent|"
        r"field\s+service\s+representative")),
    ("hospitality_retail", _rx(
        r"(?:photo\s+)?set\s+manager|retail\s+(?:set-?up|reset)|dishwasher|food\s+expeditor|stewards?|barkeeper|"
        r"kuchenhilfe|spulkraft|servicekraft|pizzabacker|pizzaiolo|server\s+(?:-|liaison)|salonie|"
        r"(?:department\s+)?manager\s+trainee")),
    ("customer_success_support", _rx(
        r"client\s+care|customer\s+relations|member\s+(?:services?|experience)|service\s+cent(?:er|re)\s+support|"
        r"passenger\s+(?:service|experience)|helpline|service\s+(?:advisor|associate)")),
    ("sales", _rx(
        r"(?:client|account)\s+exec(?:utive)?|client\s+relationship|account\s+(?:associate|management|development)|"
        r"accounts\s+acquisition|customer\s+business|leasing|partnerships")),
    ("finance", _rx(
        r"economist|f&a|insurance\s+risk|risk\s+intern\w*|credit\s+intern\w*|payment\s+posting|fincrime|"
        r"transaction\s+(?:monitoring|services)|transfer\s+pricing|regulatory\s+reporting|card\s+services|"
        r"bank\s+representative|disputes\s+investigator|bill\s+payments")),
    ("legal", _rx(r"(?:1l|2l)\s+summer\s+associate|contractadviseur|privacy\s+law|government\s+relations")),
    ("marketing_growth", _rx(
        r"brand\s+(?:manager|specialist)\w*|media\s+strategy|paid\s+social|community\s+management|public\s+affairs|"
        r"communicat(?:ie|ions)\s+(?:intern\w*|\d{4})")),
)

# Department/team names a board gives (Greenhouse departments, Workday job
# families): used only when the title names no family. filters.py warns that a
# board's own category can be wrong, so it never overrides the title.
_DEPT_RULES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = tuple(
    (fam, rx) for fam, rx in _FAMILY_RULES if fam not in ("skilled_trades", "operations", "hospitality_retail"))
_DEPT_GENERIC = re.compile(r"\b(?:engineering|r&d|technology|tech|product\s+development)\b")


# The title's head: the part before the first separator that starts a qualifier
# (" - ", " – ", ",", "(", "|", ":", " / ").
_HEAD_SPLIT = re.compile(r"\s+[-–—|/]\s*|\s*[,(|:\[]\s*|[-–—]\s+")


# A head decides only when it names a role noun itself: a company or product prefix
# ("Tencent Cloud - Sales Representative") or a bare word ("Coder - Outpatient") does not.
_HEAD_ROLE = re.compile(
    r"\b(?:\w*engineer\w*|developer|programmer|scientist|designer|architect|analyst|administrator|tester|"
    r"owner|researcher|physicist|technologist|sde|swe|sdet|devops|sre|mts|member\s+of\s+(?:the\s+)?technical\s+staff)\b")


# A tech role noun beside a trade, care, money or shop word ("Driver Development Engineer", "Nurse
# Informatics Developer", "Tax Technology Developer", "Kernel Driver"): the tech role is the job.
_TECH_ROLE = _rx(
    r"(?:software|informatics|technology|systems?|kernel|device\s+drivers?|drivers?\s+development)\s+"
    r"(?:(?:development|design)\s+)?(?:engineers?|developers?)|kernel\s+(?:\w+\s+)?drivers?")
_DOMAIN_WORD_FAMILIES = frozenset(("healthcare", "finance", "skilled_trades", "hospitality_retail", "operations"))


def _rule_family(t: str) -> Optional[str]:
    """The first strong title rule matching the folded text, or None."""
    for fam, rx in _FAMILY_RULES:
        if rx.search(t):
            return fam
    return None


def row_family(row: dict) -> str:
    """The family of one job or internship lake row (its title, then its board department)."""
    return family_of(row.get("title") or "", row.get("team") or row.get("department"))


# A posting an employer left on its board while trying out its hiring system.
_TRIAL_POSTING = (r"^\W*test(?:\W*\d+)?\W*$|"
                  r"^\W*test\s+(?:employee|job|posting|requisition|vacancy|candidate)\b(?!\s+(?:engineer|analyst))")
_NOT_A_POSTING = _rx(_APPLICATION_POOL + "|" + _TRIAL_POSTING)
# Titles with an intern word that are no internship: a pool, a board seat, or the staff job of running
# or recruiting for an internship programme.
_NOT_AN_INTERNSHIP = _rx(
    _APPLICATION_POOL + r"|board\s+of\s+directors|board\s+(?:member|directorship|seat)|"
    r"non-?executive\s+director|"
    r"intern(?:ship)?s?\s+(?:programs?|programmes?)\s+(?:manager|coordinator|director|lead|specialist|recruiter|administrator)|"
    r"intern(?:ship)?\s+(?:coordinator|recruiter)|"
    r"(?:manager|director|head|lead|coordinator|supervisor)\s*(?:of|,|-)\s*(?:the\s+)?intern(?:ship)?s?(?:\s+(?:programs?|programmes?))?|"
    r"(?:recruiter|recruiting\s+(?:manager|coordinator|specialist|lead))\b.*\(\s*intern(?:ship)?s?")


def served_family(family: Optional[str], internship: bool = False, title: Optional[str] = None) -> bool:
    """Whether a posting of this family is served. Full-time jobs: a tech family, or no family named.
    Internships: every family (tech is ranked first by the readers), unless ``title`` is no internship.
    A talent pool, general application or trial posting is never served (``_NOT_A_POSTING``)."""
    t = fold(title or "")
    if _NOT_A_POSTING.search(t):
        return False
    if family in TECH_FAMILIES:
        return True
    if internship:
        return not _NOT_AN_INTERNSHIP.search(t)
    return family in (None, UNKNOWN_FAMILY)


def named_family(title: Optional[str]) -> Optional[str]:
    """The family a role noun of the title itself names (the strong title rules), else None.
    No board department and no weak word: "Senior Engineer" names none."""
    t = fold(title)
    fam = _rule_family(t)
    if fam is not None and fam not in TECH_FAMILIES:
        # A qualifier after the role ("Software Engineer - DTI Marketing", "Platform
        # Engineer, Finance Systems") names the team, not the job: when the title's
        # head names a tech role outright, the head decides.
        head = _HEAD_SPLIT.split(t, 1)[0]
        head_fam = _rule_family(head) if head != t and _HEAD_ROLE.search(head) else None
        if head_fam in TECH_FAMILIES:
            return head_fam
        if fam in _DOMAIN_WORD_FAMILIES and _TECH_ROLE.search(t):
            return "sde_general"
    return fam


def family_of(title: Optional[str], department: Optional[str] = None) -> str:
    """The role family named by the title; else by the department; else by a weak
    technical word in the title (``_WEAK_RULES``); else by ``_FALLBACK_RULES``; else by the non-tech
    occupation tables (``core.occupations``); else ``other``."""
    fam = named_family(title)
    if fam is not None:
        return fam
    t = fold(title)
    d = fold(department)
    if d:
        for fam, rx in _DEPT_RULES:
            if rx.search(d):
                return fam
    for fam, rx in _WEAK_RULES:
        if rx.search(t):
            if fam == "core_engineering" and _ENG_MANAGEMENT.search(t):
                continue
            return fam
    for fam, rx in _FALLBACK_RULES:
        if rx.search(t):
            return fam
    return occupations.occupation_family(t) or UNKNOWN_FAMILY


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
    r"head\s+of|global\s+head|chief|(?:cto|ceo|cfo|coo|ciso|cmo|cpo|cio)(?!\s+(?:office|org\w*|team|staff)\b)|"
    r"president|managing\s+partner|"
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
    r"\b(?:lead|leader|lider|tech\s+lead|team\s+lead|principal|princ|prncpl|distinguished|architect|"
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
    if _ENTRY_STRONG.search(t) and not _SENIOR.search(t) and not _runs_early_careers(t):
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
        return _band(exp)
    if stage == "early":
        return "entry"
    if stage == "senior":
        return "senior"
    return None


# Words that name who a programme or a support desk serves, not the holder's own level.
_AUDIENCE_WORDS = re.compile(r"\b(?:campus|early[\s-]?careers?|emerging\s+talent|university|graduate\s+(?:programme|program|scheme)|"
                             r"level\s*[- ]?\s*1|l1)\b")
_LEADS = re.compile(r"\b(?:lead|leader|principal)\b")
_LEARNER = re.compile(r"\b(?:trainees?|traineeship|apprentice\w*)\b")


def _runs_early_careers(t: str) -> bool:
    """A leadership title that only mentions early-career people or level 1 ("Director, Early
    Careers", "Engineering Manager, L1 Support"): never an entry job."""
    if not _AUDIENCE_WORDS.search(t) or _LEARNER.search(t):
        return False
    return bool(_DIRECTOR.search(t) or (_MANAGER.search(t) and not _IC_MANAGER.search(t))
                or (_LEADS.search(t) and not _NOT_LEAD.search(t)))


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
           "dusseldorf": "Dusseldorf", "walldorf": "Walldorf",
           "dresden": "Dresden", "leipzig": "Leipzig", "bremen": "Bremen", "hannover": "Hannover", "nuremberg": "Nuremberg",
           "nurnberg": "Nuremberg", "karlsruhe": "Karlsruhe", "manching": "Manching", "ulm": "Ulm"},
    "FR": {"paris": "Paris", "lyon": "Lyon", "toulouse": "Toulouse", "bordeaux": "Bordeaux", "grenoble": "Grenoble",
           "marseille": "Marseille", "nantes": "Nantes", "rennes": "Rennes", "lille": "Lille", "strasbourg": "Strasbourg",
           "montpellier": "Montpellier", "brest": "Brest", "cannes": "Cannes", "saint nazaire": "Saint-Nazaire",
           "saint-nazaire": "Saint-Nazaire", "velizy-villacoublay": "Velizy-Villacoublay", "gennevilliers": "Gennevilliers",
           "palaiseau": "Palaiseau", "elancourt": "Elancourt", "sophia antipolis": "Sophia Antipolis", "marignane": "Marignane"},
    "NL": {"amsterdam": "Amsterdam", "rotterdam": "Rotterdam", "eindhoven": "Eindhoven", "utrecht": "Utrecht",
           "the hague": "The Hague"},
    "CH": {"zurich": "Zurich", "geneva": "Geneva", "geneve": "Geneva", "lausanne": "Lausanne", "basel": "Basel"},
    "ES": {"madrid": "Madrid", "barcelona": "Barcelona", "valencia, spain": "Valencia", "getafe": "Getafe",
           "sevilla": "Seville", "seville": "Seville", "albacete": "Albacete", "bilbao": "Bilbao", "malaga": "Malaga",
           "zaragoza": "Zaragoza"},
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
    "AE": {"dubai": "Dubai", "abu dhabi": "Abu Dhabi", "al ain": "Al Ain", "sharjah": "Sharjah"}, "SA": {"riyadh": "Riyadh", "jeddah": "Jeddah"},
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
           "guadalajara": "Guadalajara", "monterrey": "Monterrey", "queretaro": "Queretaro",
           "tijuana": "Tijuana", "saltillo": "Saltillo"},
    "AR": {"buenos aires": "Buenos Aires"}, "CO": {"bogota": "Bogota", "medellin": "Medellin"},
    "CL": {"santiago": "Santiago"}, "PH": {"manila": "Manila", "makati": "Makati", "cebu": "Cebu",
                                       "quezon city": "Quezon City", "taguig": "Taguig", "pasig": "Pasig"},
    "RO": {"bucharest": "Bucharest", "bucuresti": "Bucharest", "cluj-napoca": "Cluj-Napoca"},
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
# Country
# --------------------------------------------------------------------------- #
# ``country_of`` reads an ISO-2 country from a posting's location text when the
# sweep's region bucket (core.filters.location_bucket: US / India only) names
# none. It reads only explicit forms, one location part at a time, in this order:
#   1. India: the sweep's own India words (filters.INDIA_RE: cities, states, "India").
#   2. A country name or ISO-3 code ("Taichung, Taiwan", "Dresden,DEU", "JPN - TOKYO").
#   3. An ISO-2 country prefix with a region code ("CA.ON.Mississauga", "US-CA-San Jose").
#   4. US shapes: a ZIP after a state code, "Town, ST", "Town-ST", "ST - Town",
#      "Town, State", "USA" / "United States". A US state code wins over a
#      world city of the same name ("Rome, NY", "Melbourne, FL").
#   5. A region that names its country (Ontario, Baden-Wurttemberg, Scotland, NSW).
#   6. A known city (the city table above: "London", "Mountain View"); then the
#      weak no-comma forms: "Town ST" (filters.US_CODE_NOCOMMA_RE, never an Indian
#      state code) is US, an Indian state code alone ("Hosur Krishnagiri TN") is IN.
# A location whose parts name different countries gives None, as does one with no
# explicit form ("2 Locations", "Remote").
_COUNTRY_NAMES = {
    "india": "IN", "united states": "US", "united states of america": "US", "usa": "US", "u.s.a.": "US",
    "united kingdom": "GB", "great britain": "GB", "canada": "CA", "germany": "DE", "deutschland": "DE",
    "france": "FR", "australia": "AU", "singapore": "SG", "ireland": "IE", "netherlands": "NL",
    "the netherlands": "NL", "nederland": "NL", "japan": "JP", "switzerland": "CH", "schweiz": "CH", "suisse": "CH",
    "spain": "ES", "espana": "ES", "italy": "IT", "italia": "IT", "brazil": "BR", "brasil": "BR", "china": "CN",
    "israel": "IL", "sweden": "SE", "sverige": "SE", "norway": "NO", "norge": "NO", "denmark": "DK",
    "danmark": "DK", "finland": "FI", "poland": "PL", "polska": "PL", "south africa": "ZA", "nigeria": "NG",
    "kenya": "KE", "united arab emirates": "AE", "new zealand": "NZ", "south korea": "KR", "korea": "KR",
    "republic of korea": "KR", "portugal": "PT", "belgium": "BE", "belgique": "BE", "austria": "AT",
    "osterreich": "AT", "indonesia": "ID", "philippines": "PH", "pakistan": "PK", "bangladesh": "BD",
    "sri lanka": "LK", "nepal": "NP", "egypt": "EG", "greece": "GR", "taiwan": "TW", "malaysia": "MY",
    "saudi arabia": "SA", "kingdom of saudi arabia": "SA", "hong kong": "HK", "thailand": "TH",
    "colombia": "CO", "bulgaria": "BG", "czechia": "CZ", "czech republic": "CZ", "argentina": "AR",
    "vietnam": "VN", "viet nam": "VN", "chile": "CL", "lithuania": "LT", "costa rica": "CR", "hungary": "HU",
    "ukraine": "UA", "turkey": "TR", "turkiye": "TR", "romania": "RO", "croatia": "HR", "qatar": "QA",
    "puerto rico": "PR", "slovakia": "SK", "slovenia": "SI", "serbia": "RS", "estonia": "EE", "latvia": "LV",
    "luxembourg": "LU", "morocco": "MA", "maroc": "MA", "uruguay": "UY", "ecuador": "EC",
    "guatemala": "GT", "dominican republic": "DO", "kuwait": "KW", "bahrain": "BH", "oman": "OM",
    "tunisia": "TN", "ghana": "GH", "uganda": "UG", "tanzania": "TZ", "rwanda": "RW", "ethiopia": "ET",
    "cyprus": "CY", "malta": "MT", "iceland": "IS", "mexico": "MX", "united arab emirates (uae)": "AE",
    "macau": "MO", "macao": "MO", "el salvador": "SV", "honduras": "HN", "nicaragua": "NI",
    "bosnia and herzegovina": "BA", "north macedonia": "MK", "albania": "AL", "moldova": "MD",
    "kazakhstan": "KZ", "uzbekistan": "UZ", "algeria": "DZ", "senegal": "SN", "ivory coast": "CI",
    "cote d'ivoire": "CI", "cameroon": "CM", "zambia": "ZM", "zimbabwe": "ZW", "mauritius": "MU",
    # longer names that contain a country name: matched first (longest wins)
    "new mexico": "US", "northern ireland": "GB",
}
# Names a US place also carries are left out: Georgia, Jersey, Lebanon (IN, PA),
# Jordan (UT), Panama (City, FL), Peru (IN), Lima (OH), Mexico (NY).
_COUNTRY_SHORT = {"us": "US", "uk": "GB", "uae": "AE", "ksa": "SA", "prc": "CN"}  # a whole part only
_ISO3 = {
    "USA": "US", "IND": "IN", "GBR": "GB", "CAN": "CA", "DEU": "DE", "FRA": "FR", "AUS": "AU", "SGP": "SG",
    "IRL": "IE", "NLD": "NL", "JPN": "JP", "CHE": "CH", "ESP": "ES", "ITA": "IT", "BRA": "BR", "CHN": "CN",
    "ISR": "IL", "SWE": "SE", "NOR": "NO", "DNK": "DK", "FIN": "FI", "POL": "PL", "ZAF": "ZA", "MEX": "MX",
    "KOR": "KR", "TWN": "TW", "PRT": "PT", "BEL": "BE", "AUT": "AT", "IDN": "ID", "PHL": "PH", "MYS": "MY",
    "THA": "TH", "VNM": "VN", "HKG": "HK", "ARE": "AE", "SAU": "SA", "CZE": "CZ", "HUN": "HU", "ROU": "RO",
    "GRC": "GR", "TUR": "TR", "ARG": "AR", "COL": "CO", "CHL": "CL", "CRI": "CR", "NZL": "NZ", "PRI": "PR",
    "BGR": "BG", "LTU": "LT", "UKR": "UA", "EGY": "EG", "MAR": "MA", "PAK": "PK", "SVK": "SK", "HRV": "HR",
}
_ISO2_PREFIX = {"US", "CA", "IN", "GB", "DE", "FR", "AU", "MX", "BR", "CN", "JP"}
_COUNTRY_NAME_RE = re.compile(r"(?<!\w)(" + "|".join(
    re.escape(n) for n in sorted(_COUNTRY_NAMES, key=len, reverse=True)) + r")(?!\w)")
# ISO-2 codes written after the last comma ("Graz, AT", "Ramos Arizpe, MX"); a US
# state code there is read as the state (US shapes), never as a country.
_ISO2_LAST = (set(_COUNTRY_NAMES.values()) | {"UK"}) - set(_US_CODES)
_ISO3_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(_ISO3) + r")(?![A-Za-z])")
_ISO2_PREFIX_RE = re.compile(r"^\s*(" + "|".join(sorted(_ISO2_PREFIX)) + r")\s*[.\-]\s*[A-Z]{2,3}\s*[.\-]")
_US_CODE = "|".join(_US_CODES)
_US_SHAPES = (
    re.compile(r"\b(?:" + _US_CODE + r")\s*,?\s+\d{5}(?:-\d{4})?\b"),            # "Grimes, IA 50111", "Erie PA, 16502"
    re.compile(r",\s*(?:" + _US_CODE + r")(?![A-Za-z])"),                           # "Plano, TX", "Boise, ID - Main"
    re.compile(r"[a-z]-(?:" + _US_CODE + r")\s*$"),                                  # "Newton-MA"
    re.compile(r"^\s*(?:" + _US_CODE + r")\s+-\s+[A-Z][a-z]"),                       # "KS - Topeka"
    re.compile(r"(?i)\b(?:" + "|".join(sorted(filters.US_STATES, key=len, reverse=True)) + r")\s*$"),  # "Boise, Idaho"
    re.compile(r"(?i)\b(?:united\s+states|usa|u\.s\.a?\.?)(?![\w.])"),
)
_REGIONS = {
    "CA": r"ontario|quebec|british\s+columbia|alberta|manitoba|saskatchewan|nova\s+scotia|new\s+brunswick|"
          r"newfoundland(?:\s+and\s+labrador)?|prince\s+edward\s+island",
    "AU": r"new\s+south\s+wales|nsw|queensland|qld|western\s+australia|south\s+australia|tasmania",
    "GB": r"england|scotland|wales|northern\s+ireland",
    "DE": r"baden-?\s*wurttemberg|bayern|bavaria|nordrhein-?\s*westfalen|north\s+rhine-?\s*westphalia|hessen|hesse|"
          r"niedersachsen|lower\s+saxony|sachsen|saxony|rheinland-?\s*pfalz|thuringen|brandenburg|schleswig-?\s*holstein",
}
_REGION_RE = tuple((cc, re.compile(r"(?<![\w-])(?:" + rx + r")(?![\w-])")) for cc, rx in _REGIONS.items())
_CA_PROVINCE_CODE = re.compile(r",\s*(?:ON|QC|BC|AB|MB|SK|NS|NB|NL|PE)(?![A-Za-z])")
_PART_SPLIT = re.compile(r"\s*(?:;|\||•|\n|\s/\s|\s+or\s+)\s*")


def _part_country(raw: str) -> Optional[str]:
    t = fold(raw)
    if not t:
        return None
    if filters.INDIA_RE.search(raw):
        return "IN"
    m = _COUNTRY_NAME_RE.search(t)
    if m:
        return _COUNTRY_NAMES[m.group(1)]
    last = t.split(",")[-1].strip(" .")
    if last in _COUNTRY_SHORT:  # "Remote, US", "Worksop, UK"
        return _COUNTRY_SHORT[last]
    last_raw = raw.split(",")[-1].strip(" .")
    if len(raw.split(",")) > 1 and last_raw in _ISO2_LAST:
        return "GB" if last_raw == "UK" else last_raw
    m = _ISO2_PREFIX_RE.match(raw)
    if m:
        return m.group(1)
    m = _ISO3_RE.search(raw)
    if m:
        return _ISO3[m.group(1)]
    if _CA_PROVINCE_CODE.search(raw):
        return "CA"
    if any(rx.search(raw) for rx in _US_SHAPES):
        return "US"
    for cc, rx in _REGION_RE:
        if rx.search(t):
            return cc
    m = _CITY_RE.search(t)
    city_cc = _CITY[m.group(0)][1] if m else None
    if city_cc and city_cc != "US":  # "Abu Dhabi Abu Dhabi AZ": a known city beats a code with no comma
        return city_cc
    if filters.US_CODE_NOCOMMA_RE.search(raw) and not filters.INDIA_STATE_CODE_RE.search(raw):
        return "US"
    if filters.INDIA_STATE_CODE_RE.search(raw):  # "Hosur Krishnagiri TN", as location_bucket reads it
        return "IN"
    return city_cc


def is_country_name(text: Optional[str]) -> bool:
    """Whether the whole text is a country's name."""
    return fold(text or "") in _COUNTRY_NAMES


def country_of(location: Optional[str]) -> Optional[str]:
    """ISO-2 country named by a location, or None (see the rules above)."""
    found = {c for c in (_part_country(p) for p in _PART_SPLIT.split(str(location or ""))) if c}
    return found.pop() if len(found) == 1 else None


# --------------------------------------------------------------------------- #
# One row
# --------------------------------------------------------------------------- #
_BUCKET_COUNTRY = {filters.US_LOCATED: "US", filters.US_REMOTE: "US",
                   filters.INDIA_LOCATED: "IN", filters.INDIA_REMOTE: "IN"}
# Workday lists a posting with several locations as "N Locations"; its own posting
# URL still names the primary one (".../job/Bangalore-India/Title_R123").
_MULTI_LOCATIONS = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)
_WORKDAY_JOB_SLUG = re.compile(r"^https?://[^/]*\.myworkdayjobs\.com/(?:[^/]+/)*job/([^/?#]+)/[^/?#]+")


def listed_location(location: Optional[str], url: Optional[str]) -> str:
    """The location text a posting states: its location, or, for a Workday "N Locations"
    posting, the primary location its own posting URL names ("Bangalore India")."""
    loc = str(location or "")
    if _MULTI_LOCATIONS.match(loc):
        m = _WORKDAY_JOB_SLUG.match(str(url or ""))
        if m:
            return " ".join(urllib.parse.unquote(m.group(1)).replace("-", " ").split())
    return loc


def job_country(row: dict) -> Optional[str]:
    """ISO-2 country of a job or internship lake row: the sweep's US/India bucket
    (filters.location_bucket) as the rule reads the row's location now, else the bucket
    stored when it was swept (it also carries the sweep's India-source hint), else
    ``country_of``. A stored bucket goes stale when the rule is fixed ("Hyderabad -
    Phoenix Aquila, India" was once bucketed US) and the board is not re-read."""
    loc = listed_location(row.get("location"), row.get("url"))
    hint = filters.india_hint(row.get("platform") or "", row.get("url") or "", row.get("company_domain") or "")
    return (_BUCKET_COUNTRY.get(filters.location_bucket(loc, hint))
            or _BUCKET_COUNTRY.get(row.get("location_bucket")) or country_of(loc))


# Numbers of years a posting only wishes for: the word said on the number itself ("Preferred:
# 8+ years", "3+ years preferred") or a heading of wishes above it. "3+ years, ideally in
# banking" wishes for the banking, not the years.
_WISHED_BEFORE = re.compile(r"(?:prefer\w*|ideally|desirable|desired|nice[\s-]to[\s-]have|bonus|a\s+plus)\b"
                            r"(?:\s*[:,\-\u2013]|\s+(?:is|at\s+least|minimum|of|to\s+have))*\s*$", re.I)
_WISHED_AFTER = re.compile(r"^[^.;•()\d]{0,60}?\b(?:preferred|a\s+plus|a\s+bonus|desirable|desired|an?\s+advantage|"
                           r"nice[\s-]to[\s-]have)\b(?!\s+(?:skills|qualifications|experience|requirements))|"
                           r"^[^.;•()\d]{0,60}?\(\s*preferred\s*\)\s*(?:,|(?-i:(?=[A-Z])))", re.I)
_WISH_HEADING = re.compile(r"\b(?:preferred|desired|bonus)\s+(?:skills|qualifications|experience|requirements)|"
                           r"\bnice[\s-]to[\s-]haves?\b", re.I)
_NEED_HEADING = re.compile(r"\b(?:required|minimum|basic|mandatory)\s+(?:qualifications|skills|experience|requirements)|"
                           r"\brequirements\s*:|\bmust[\s-]haves?\b", re.I)


_WISH_REACH = 200  # how far a heading of wishes reaches


def _under_wish_heading(before: str) -> bool:
    before = before[-_WISH_REACH:]
    wish = max((m.start() for m in _WISH_HEADING.finditer(before)), default=-1)
    return wish >= 0 and wish > max((m.start() for m in _NEED_HEADING.finditer(before)), default=-1)


# A part of a larger requirement in the same sentence ("8 years, of which 3 leading"), and a
# posting that hires at several grades.
_PART_OF = re.compile(r"(?:\bof\s+which\b|\bincluding\b|,\s*with\b)[^.;•*]{0,30}$", re.I)
_SEVERAL_GRADES = re.compile(r"\byears?\b[^.]{0,100}(?:based|depending)\s+on\s+(?:the\s+)?(?:job\s+)?(?:level|grade)\b|"
                             r"hir\w+\s+(?:at|for)\s+multiple\s+levels", re.I)
_COURSE_LENGTH = re.compile(r"^[\s-]*(?:college|university|degree|program|course|diploma|bachelor)", re.I)


# Years that are no minimum: a ceiling ("up to 5 years"), or what stands in for a degree.
_CEILING = re.compile(r"\b(?:up\s+to|maximum(?:\s+of)?|no\s+more\s+than|less\s+than|fewer\s+than)\s*$", re.I)
_IN_LIEU = re.compile(r"^(?:(?!\b(?:preferred|qualifications)\b)[^.;•\d]){0,150}?(?-i:\bin\s+lieu\s+of\b)", re.I)


# How two stated requirements stand to each other, read from the words between them and the
# degree each is tied to. One table per relation.
_BOUNDARY = re.compile(r"(?<!\b[A-Z])(?<!\be\.g)(?<!\bi\.e)\.(?=\s)|[;\u2022\u25cf\u25aa\u25e6*]|\s[-\u2013]\s")
_SENTENCE = re.compile(r"[.;\u2022\u25cf\u25aa\u25e6]")
_OR_NEXT = re.compile(r"\bor\b\s*[,:]?\s*(?:(?:at\s+least|a\s+minimum\s+of|minimum(?:\s+of)?|with|an?)\s+){0,3}$", re.I)
# A comma before "or" is left out: it closes lists of skills as often as it joins requirements.
_OR_JOIN = re.compile(r"(?-i:\bOR\b)|;\s*or\b|\balternatively\b|\bmay\s+qualify\s+with\b", re.I)
_BOTH = re.compile(r"\b(?:and|plus|including|of\s+which|as\s+well\s+as|along\s+with)\b", re.I)
_DEGREES = (("bachelor", re.compile(r"\bbachelor|\bb\.\s?[sae]\.|(?-i:\bB[SA]c?\b)|\bb\.?\s?tech\b|\bundergraduate\s+degree", re.I)),
            ("master", re.compile(r"\bmaster(?:'|\u2019)?s\b|\bmaster\s+(?:degree|of)\b|\bm\.\s?s\.|\bmba\b|\bm\.?\s?tech\b|"
                                  r"(?-i:\bMSc?\b(?!\s+(?:Office|SQL|Excel|Windows|Azure|Dynamics|Teams|Access|Word|Project)))", re.I)),
            ("doctorate", re.compile(r"\bph\.?\s?d\b|\bdoctora(?:te|l)\b", re.I)),
            ("associate", re.compile(r"\bassociate(?:'|\u2019)?s?\s+degree|\bassoc\.?(?=\s*\+)", re.I)),
            ("school", re.compile(r"\bhigh\s+school\b|\bged\b", re.I)),
            ("diploma", re.compile(r"(?<!school )\bdiploma\b", re.I)),
            ("any", re.compile(r"\bwith\s+(?:a\s+)?degree\b", re.I)),
            ("none", re.compile(r"\b(?:without|no|not\s+possess(?:ing)?)\s+(?:a\s+)?degree\b", re.I)))
# A ladder of grades: each number belongs to a level, and which applies is not told.
_LADDER = re.compile(r"\blevel\s*(?:\d|I{1,3}\b|IV\b)|\b(?:senior|junior|mid|principal|lead|staff)[\s-]+(?:level|role|position)|"
                     r"\b(?:senior|staff|principal|junior)\s*:|\bqualifications\s+(?:for|as)\b|(?-i:\b(?:II|III|IV)\s*:)|"
                     r"\b(?:senior|mid)\s*(?:-\s*level\b|/\s*[PL]?\d)|\ball\s+levels\b", re.I)


# A numbers-only list ("9+ years required. 7+ years required.") tells nothing about which holds.
_BARE_ITEM = re.compile(r"^\s*(?:of\s+(?:related\s+)?experience)?\s*(?:is\s+)?(?:required)?\s*[.;,]?\s*$", re.I)
# Words that leave open whether two requirements both apply; then neither is assumed.
_DOUBT = re.compile(r"\b(?:without|qualify|qualification\s+level|levels?|grade|tier|depending|substitut\w*|either)\b|"
                    r"\bsegments?\b|\btypically\s+looks\b|(?-i:\b(?:II|III|IV)\b)", re.I)


def _degree(clause: str, nearest_end: bool) -> Optional[str]:
    """The degree a clause names, the one nearest its end or its start."""
    named = [(m.start(), name) for name, pattern in _DEGREES for m in pattern.finditer(clause)]
    return (max(named) if nearest_end else min(named))[1] if named else None


def _tied_to_degrees(flat: str, first: Tuple[float, int, int], second: Tuple[float, int, int]) -> bool:
    """True when each number carries its own degree: both named before their number
    ("Bachelor's and 5 years ... Master's and 3") or both after it."""
    before = (_BOUNDARY.split(flat[max(0, first[1] - 100):first[1]])[-1],
              _BOUNDARY.split(flat[max(first[2], second[1] - 100):second[1]])[-1])
    # A degree after the number may follow a dash ("6 years' experience - High School.").
    after = (_SENTENCE.split(flat[first[2]:min(second[1], first[2] + 80)])[0],
             _SENTENCE.split(flat[second[2]:second[2] + 80])[0])
    leads = _degree(before[0], True) is not None
    own = [_degree(clause, leads) for clause in (before if leads else after)]
    if own[1] == "none" or _degree(_SENTENCE.split(flat[second[2]:second[2] + 80])[0], False) == "none":
        return True  # "... or 5 years if you have no degree" is an alternative by itself
    return bool(own[0] and own[1] and own[0] != own[1])


# "A degree or 7 years": those years stand in for the degree, beside whatever else is asked.
_FOR_A_DEGREE = re.compile(r"\b(?:degree|university|diploma)\b[^.;\u2022]{0,80}\bor\s+"
                           r"(?:(?:at\s+least|a\s+minimum\s+of|minimum|equivalent)\s+){0,2}$", re.I)


def _relation(flat: str, first: Tuple[float, int, int], second: Tuple[float, int, int]) -> Optional[str]:
    """``either`` (alternatives: one is enough), ``both`` (all apply) or None (not shown)."""
    gap = flat[first[2]:second[1]]
    if _FOR_A_DEGREE.search(flat[max(0, first[1] - 120):first[1]]):
        return None
    if _LADDER.search(gap) or re.search(r"\bpreferred\s*:", gap, re.I):
        return None
    if _OR_NEXT.search(gap) or _OR_JOIN.search(gap):
        return "either"
    if _tied_to_degrees(flat, first, second):
        return "either"
    if re.search(r"\bor\b", _BOUNDARY.split(gap)[-1], re.I):
        return None
    if _BARE_ITEM.search(gap) or _DOUBT.search(gap):
        return None
    return "both" if _BOUNDARY.search(gap) or _BOTH.search(gap) else None


def _requirements(text: str) -> Tuple[str, List[Tuple[float, int, int]]]:
    """(the text on one line, [(minimum, start, end)] of the years it requires:
    ``filters.experience_signals`` without wishes, the lengths of courses and the parts of a
    larger requirement)."""
    flat = " ".join(text.split())
    found, at, whole = [], 0, None
    for low, _high, quote in filters.experience_signals(flat)[0]:
        i = flat.find(quote, at)
        i = flat.find(quote) if i < 0 else i
        at = i + len(quote)
        before = re.split(r"[.;•]\s", flat[max(0, i - 80):i])[-1]
        after = flat[at:at + 70]
        if low > 25 or _COURSE_LENGTH.search(after) or (low and _CEILING.search(before)):
            continue
        if _IN_LIEU.search(flat[at:at + 170]):
            continue
        if _WISHED_BEFORE.search(before) or _WISHED_AFTER.search(after) or _under_wish_heading(flat[:i]):
            continue
        if whole and low <= whole[0] and _PART_OF.search(flat[whole[1]:i]):
            continue
        whole = (low, at)
        found.append((low, i, at))
    return flat, found


def required_years(text: Optional[str]) -> Tuple[bool, Optional[float]]:
    """(stated, years): whether a posting's text speaks of years of experience, and the minimum
    its level may be read from. Several requirements count when all read as the same level. When
    they differ and every one asks 2 or more years: the highest if all apply, the lowest if they
    are alternatives. Otherwise nothing says which holds: (True, None)."""
    if not text or not filters.experience_signals(text)[0]:
        return False, None
    flat, found = _requirements(text)
    lows = [low for low, _start, _end in found]
    if not lows or _SEVERAL_GRADES.search(text):
        return True, None
    if len({_band(low) for low in lows}) == 1:
        return True, min(lows)
    if min(lows) <= 1:
        return True, None
    relations = {_relation(flat, first, second) for first, second in zip(found, found[1:])}
    if relations == {"both"}:
        return True, max(lows)
    return True, min(lows) if relations == {"either"} else None


def _band(years: float) -> str:
    """The level a number of required years reads as."""
    return "entry" if years <= 1 else "mid" if years < 5 else "senior"


def row_level(row: dict, record_type: Optional[str] = None) -> Optional[str]:
    """The seniority one job or internship lake row is served with (``level_of`` on its stored fields)."""
    internship = record_type == "internship" or row.get("is_internship") is True
    text = row.get("description")
    stated, years = required_years(text)
    # The sweep's stage is read from the same years: it cannot settle what they leave open.
    stage = None if stated and years is None else row.get("stage_resolved")
    experience_min = years if stated else row.get("experience_min")
    if not stated and text and filters.holds_non_experience_years(text):
        # What the row stores may have been read from an age or the employer's history.
        experience_min, stage = None, None if stage == "senior" else stage
    return level_of(row.get("title") or "", internship=internship, employment_type=row.get("employment_type"),
                    experience_min=experience_min, stage=stage,
                    board_level=row.get("level"))


# A stored value its board's list cannot state (rows swept before the adapter stopped assuming it):
# Workable's feed flags remote only.
_ASSUMED_WORKPLACE = frozenset((("workable", "onsite"),))


def _structured_workplace(row: dict) -> Any:
    value = row.get("workplace")
    return None if (row.get("platform"), value) in _ASSUMED_WORKPLACE else value


def facts(row: dict, country: Optional[str] = None, record_type: Optional[str] = None) -> Dict[str, Optional[str]]:
    """{family, level, workplace, city} for one job or internship lake row.
    ``country``: the row's served ISO-2 country (guards the city).
    ``record_type``: ``internship`` when the row is served as an internship."""
    title = row.get("title") or ""
    return {
        "family": row_family(row),
        "level": row_level(row, record_type),
        "workplace": workplace_of(row.get("location"), title, _structured_workplace(row)),
        "city": city_of(row.get("location"), country),
    }
