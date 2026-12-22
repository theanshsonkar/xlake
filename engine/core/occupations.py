"""Word tables for non-tech occupations no role rule of ``core.roles`` names (pure).

``occupation_family(title)`` reads an already folded title (``roles.fold``: lower case, accents
stripped) that every other rule of ``core.roles`` left unnamed, and gives it a non-tech family.
It can therefore never change a title another rule classified. A title carrying any word that
could make it a tech role (``_MAY_BE_TECH``) is left unnamed, so a tech title is never lost;
generic titles ("Manager", "Team Lead", "Associate") name no occupation and stay unnamed too.
English, Spanish, Portuguese, French, German, Italian, Dutch and Polish words.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple


def _words(*groups: str) -> "re.Pattern[str]":
    return re.compile(r"\b(?:" + "|".join(groups) + r")\b")


# Anything here keeps the title unnamed. "technologist" (a medical or lab job) is not one of them.
_MAY_BE_TECH = re.compile(
    r"\b(?:\w*software\w*|it|ti|sw|hw|tech(?:nical|nology|nologies)?|techops|technologie|technologia|tecnologi\w*|technique\w*|digital|systems?|sistemas|systemes|"
    r"data|dados|datos|donnees|daten|cyber|cloud|platforms?|web|net|computer|computing|informati\w*|informatique|"
    r"automation|automati\w*|networks?|solutions?|architect|developer|desenvolvedor\w*|programad\w*|coding|"
    r"kernel|memory(?!\s+care)|nvm|devops|ai|ia|ki|ml|robot\w*|electronic\w*|r&d|ux|ui|api|sql|sap|erp|salesforce|"
    r"servicenow|oracle|linux|wireless|telecom\w*|semiconductor|simulation|model(?:l)?(?:er|ing)|cae|"
    r"algorithm\w*|analytics|research|quantum|game|gaming|apps?|blockchain|crypto|applications?|configur\w*|"
    r"engineer\w*|engenharia|ingenier\w*|ingegner\w*|mechanical|electrical|mep|bim|infrastructure|design\w*|"
    r"tests?|teste|product(?!\s+demonstrator)|production\s+support|programmier\w*|sps|plc|structur\w*|forensic\w*|intelligence|uat|integration|new\s+grad\w*|industriali[sz]ation|praticante\w*|becari\w*|estagiari\w*|"
    r"co-?op\s+(?:student|term|position|placement)|security\s+behavio\w*)\b|\b(?:i\.t\.|ing\.)|"
    r"ソフト|エンジニア|システム|开发|開発|软件|研发|技术")

# An analyst may be a tech role: unnamed unless the title names a clearly non-tech desk.
_ANALYST = re.compile(r"\banaly(?:st|ste|sts)\b|\banalista\b")
_NON_TECH_DESK = re.compile(
    r"\b(?:contracts?|bankruptcy|compliance|sanctions|credit|collections?|claims?|tax\w*|payroll|pensions?|insurance|"
    r"broking|brokerage|loans?|lending|mortgage|bank\w*|ar|ap|accounts?|fiscal|contab\w*|contable\w*|"
    r"tesorer(?:ia|o|a)|nomina|cuentas\s+(?:por|a)\s+(?:pagar|cobrar)|facturacion)\b")

# Ordered: the first table that matches names the family.
_TABLES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("healthcare", _words(
        r"nurses?", r"lvns?", r"lpns?", r"rns?", r"cnas?|c\.n\.a\.?|stna|gna|qma|rca", r"medical", r"clinical\w*",
        r"\w*patholog\w*", r"\w*sonograph\w*", r"\w*radiolog\w*", r"therap\w*", r"behavio(?:u)?r\w*",
        r"mental\s+health", r"health\s*care|healthcare", r"hospital\w*", r"dietary|dietitians?|dieti[sc]ians?",
        r"medication|ophthalmolog\w*|hearing\s+instrument|memory\s+care|care\s+services?|(?:family\s+)?support\s+worker|health\s+advisor|p?aediatric\w*|opthalmolog\w*|\w*dontist\w*|prosthetist\w*|echocardiograph\w*|foster\s+carers?", r"resident\s+(?:care|assistant)", r"companion", r"wellness|wellbeing", r"surgery",
        r"neurolog\w*|gastroenterolog\w*|cardiolog\w*|endourolog\w*|nephrolog\w*|palliative|ob/?gyn|obstetric\w*",
        r"nocturnist|rnfa|logopad\w*|examone|pulmonolog\w*|cath\s+lab|h(?:a)?ematolog\w*|hospitalist|neurohospitalist|anesthesiolog\w*|dermatolog\w*|urolog\w*|oncolog\w*",
        r"nutrition\w*|respiratory|rehab\w*|patients?|medicine|registrar|cytolog\w*|rrt|blood\s+bank|mlt|mls|care\s+(?:partner|leader|associate|worker)",
        r"electrophysiolog\w*|imaging|mri|x-?ray|perfusion\w*|phlebotom\w*|pharmac\w*|dentists?|vets?|veterinar\w*",
        r"physicians?|doctors?|surgeons?|psychiatr\w*|psycholog\w*|hygienists?|opticians?|optometr\w*|paramedics?|emts?",
        r"audioprot\w*|horakustik\w*|hearing\s+(?:aid|care)", r"medizinisch\w*|fachangestellte\w*|mfa|zfa",
        r"aides?[\s-]+soignant\w*|soignant\w*|infirmi\w*|sage[\s-]femme|orthophonist\w*|kinesitherapeut\w*|ergotherap\w*",
        r"enfermeir\w*|enfermagem|enfermeria|farmac\w*|fisioterap\w*|odontolog\w*|dentista|psicolog\w*|medic[oa]s?",
        r"verpleegkundig\w*|verzorgende\w*|tandarts\w*|fysiotherap\w*|pflegefach\w*|\w*pfleger\w*|sanitaer\w*|sanitari[oa]s?|"
        r"infermier\w*|pielegniar\w*|opiekun\w*",
        r"direct\s+support\s+professional|practice\s+provider|specimen\s+(?:processor|processing|accessioner)|phebotom\w*|"
        r"\w*physiologist|caregiver|lpc|lcsw|bcba|midwife")),
    ("education", _words(
        r"paraprofessionals?", r"recess", r"crossing\s+patrol", r"school", r"academy", r"students?", r"adjunct",
        r"dean", r"academic", r"child\s*-?\s*care|day\s*-?\s*care|early\s+(?:childhood|years)|nanny|kids",
        r"enrol?lment|health\s+coach\w*|teachers?|tutors?|instructors?|instrutor\w*|lecturers?|professors?|educators?|coaches",
        r"librar(?:y|ian)\w*|museum|docent\w*", r"professeur\w*|formateur\w*|enseignement|ausbilder\w*|erzieher\w*|"
        r"padagog\w*|test\s+proctor|open\s+rank|profesora?s?|maestr[oa]s?|insegnant\w*|nauczyciel\w*|leraar|docenten|monitor\s+escolar")),
    ("legal", _words(
        r"contracts?\s+(?:analyst|specialist|administrator|manager|officer|associate|coordinator)", r"contracts",
        r"bankruptcy|foreclosure|probate|conveyanc\w*|sanctions|court|law|lawyers?|paralegals?|attorneys?|notar\w*",
        r"labou?r\s+(?:and|&)\s+employment|courtiers?|juridic\w*|juridique|abogad\w*|advogad\w*|jurist\w*")),
    ("finance", _words(
        r"tax\w*", r"fiscal", r"steuer(?!ung)\w*", r"payroll|controllers?|revenue\s+manager|cost\s+(?:analyst|controller)|credit\w*|crediti|secretarial|fixed\s+income|employment\s+advisor|disputes|reimbursements?|bordereaux|custody|securities\s+services|lien|(?<!blood\s)(?<!food\s)bank(?:ing|er)?|branch\s+(?:manager|head)", r"tellers?",
        r"loans?|lending|mortgage|insurance|broking|brokers?|claims?|subrogation|pensions?|collections?\s+(?:agent|officer|manager|executive|associate)|debt\s+collect\w*",
        r"accounts?\s+(?:receivable|payable)|(?:ar|ap)\s+(?:associate|executive|caller|analyst|specialist)|"
        r"(?:process\s+)?executive\s*-\s*ar|invoicing|siniestros|sinistres|branch\s+representative",
        r"controleur\s+de\s+gestion|city\s+ledger|cont[aá]bil\w*|contable\w*|comptab\w*|contabilita|ksiegow\w*|boekhoud\w*|fund",
        r"tesorer(?:ia|o|a)|nomina|cuentas\s+(?:por|a)\s+(?:pagar|cobrar)|facturacion|contas\s+a\s+(?:pagar|receber)|"
        r"accounting|accountants?|bookkeep\w*|treasury|auditors?|valuations?|actuar\w*|annuity|billing|underwrit\w*")),
    ("sales", _words(  # real estate and selling
        r"realtors?|real\s+estate|property|properties|leasing|land\s+acqu?isition|immobil\w*|inmobiliari\w*|imobiliari\w*",
        r"conseille[a-z()/]*\s+(?:de\s+vente|immobili\w*)|renewals|stock\s+associate|gun\s+vault|relationship\s+manager|account\s+leader|brewery\s+representative|land\s+manager|travel\s+agent|desarrollo\s+de\s+negocios|m&a|rental\s+(?:representative|agent|sales\w*|associate)", r"client\s+development",
        r"commercial[ei]|addett[oa]\s+(?:alle\s+)?vendit\w*|consulente\s+di\s+vendita|consultor\w*\s+de\s+(?:ventas|vendas)",
        r"verkoop\w*|verkoper\w*|accountmanager")),
    ("customer_success_support", _words(
        r"customer\s+relationship\s+(?:officer|executive|manager|representative|associate)", r"call\s+cent(?:er|re)",
        r"cust(?:omer)?\s+exp\w*|reservations?\s+manager|client\s+(?:services|servicing|onboarding)|member\s+specialist|csr|cs\s+specialist|customer\s+strategist|charge\w*\s+de\s+clientele|"
        r"experience\s+cent(?:er|re)|parts\s+advisor|reservations?\s+(?:agents?|associate)|lobby\s+ambassador|agentes?\s+de\s+reservas|passenger\s+\w+|customer\s+interaction|consumer\s+support", r"service\s+cent(?:er|re)", r"atendimento|teleoperador\w*|teleconseiller\w*|"
        r"kundenberat\w*|klantenservice|customer\s+svc",
        r"support\s+advisor|customer\s+(?:advisor|agent)|(?<!field\s)service\s+representative")),
    ("hr_people", _words(r"er\s+case|acquisition\s+de\s+talents|employee\s+relations|rh|total\s+rewards|talent\s+(?:and|&)\s+culture",
        r"talent\s+(?:attraction|sourc\w*)|human\s+capital|people\s+(?:and|&)\s+culture|hrbp|"
        r"(?:people|hr|human\s+resources)\s+(?:(?:regional|business)\s+)?(?:partner|advisor|generalist)")),
    ("marketing_growth", _words(r"news\s+director|campus\s+ambassadors?|events?|advancement|outreach|prospect\s+(?:research|management)")),
    ("skilled_trades", _words(  # transport, warehouse, trades, facilities, production, agriculture
        r"drivers?|chauffeurs?|chofer\w*|motorista\w*|\w*fahrer\w*|autista|conducteur\w*|conductors?|kierowc\w*|bestuurder\w*",
        r"deckhand|motorhand|floorhand|roustabout|derrickhand|linehaul|hostler|yard|dock|unloaders?|loaders?",
        r"shipping|receiving|stockers?|stock\s+clerk|embalador\w*|pickers?|packers?|warehous\w*",
        r"operators?|operador\w*|operari[oa]s?|operateur\w*|operatric\w*|operaio|arbeiter\w*|\w*mitarbeiter\s+(?:produktion|lager)|"
        r"mitarbeiter\s+(?:in\s+der\s+)?(?:produktion|lager|logistik)|\w*produktion\w*|production|produccion|producao|produzione",
        r"cdl|transportation|transportlogistik|\w*logistik\w*|expeditors?|shippers?|targonca\w*|bodeguer\w*|inventarios?|"
        r"ayudantes?|magasinier\w*|approvisionneu\w*|prepose\w*|miners?|mailroom|meter\s+reader|\w*elektriker\w*|\w*instandhaltung|key\s+carrier|repartidor\w*|maintainer|serviceman|deburring|polisher|upholster\w*|trimmer|general\s+help|distribution\s+cent(?:er|re)|\w*paketbearbeitung|insulators?|onderhoudstechni\w*|manufacturingtechnician|crew\s+leader|sheriff|builder\s+\d|boilermakers?|journalier\w*|selliers?|(?:mold|tool)\s+maker|groundman|almacenista\w*|zelador\w*|soldador\w*|pulidor\w*|"
        r"sicherheitsmitarbeiter\w*|agent\s+de\s+securite|bus\s+servicer|evs|environ\s+svc|environmental\s+services|utility\s+worker|sorters?|leadman|crew\s+chief|truck\w*|unload\w*|parking|premises|"
        r"facility|fleet|sanitation|hazardous\s+waste|fire\s*-?\s*fighters?|polisseur\w*|gepkezelo|visitador\s+de\s+obra|receptionnaire\w*",
        r"maintenance|mantenimiento|manutencao|manutenzione|mecanic\w*|meccanic\w*|mechani[ck]\w*|\w*mechatroniker\w*|"
        r"\w*mechaniker\w*|monteu?r\w*|monteur\w*",
        r"electricians?|eletricista\w*|electricista\w*|electricien\w*|elektri\w*|soudeur\w*|pedreiro|tecnicos?|technicians?",
        r"cleaners?|cleaning|limpieza|limpeza|\w*reinig\w*|schoonma\w*|nettoyage|pulizie|janitorial|housekeeping|laundry",
        r"pipefitters?|linemen|lineman|ironworkers?|millwrights?|concrete|masons?|roofers?|stucco|drywall|glaziers?|"
        r"carpenters?|painters?|welders?|plumbers?|fitters?|machinists?|machining|surfacing|flaggers?|lifting",
        r"detailers?|lube|tires?|tyres?|automotive|kraftfahrzeug\w*|fahrzeug\w*|zerspan\w*|schlosser\w*|schreiner\w*|tischler\w*",
        r"superintendents?|washers?|groundworkers?|laborers?|labourers?|assemblers?|guards?|porteiro|vigilante\w*|"
        r"vigilancia|inspectors?",
        r"farm\w*|livestock|ranch|harvest|forestry|agricola\w*|landwirt\w*|gardeners?|jardini\w*")),
    ("hospitality_retail", _words(
        r"stores?|in[\s-]store|boutique|shop|shops|seasonal\s+(?:associate|sales|team)|holiday|(?:christmas|seasonal)\s+temp",
        r"merch|merchandisers?|visual\s+(?:lead|associate|merch\w*)|product\s+demonstrators?|demonstrators?",
        r"bakery|baker|deli|grocery|meat|seafood|produce\s+(?:specialist|associate)|beverages?|f&b|foods?|dining",
        r"servers?|waitstaff|waiters?|bussers?|barbacks?|banquets?|commis|chefs?(?!\s+d(?:e\s+(?!rang\b|partie\b)|'))|cooks?|catering|bar|pastry|sommelier",
        r"hotel\w*|marriott|hilton|hyatt|intercontinental|resort|front\s+office|duty\s+manager|night\s+audit\w*",
        r"housem[ae]n|bellm[ae]n|bellboy|valet|lifeguards?|aquatics|spa|salon|tailor|jewel(?:l)?er\w*|beauty|barista\w*",
        r"key\s+holder|lead\s+stock|at\s+your\s+service|fragrance|fountain\s+worker|butlers?|casino|merchchandise|inn[\s-]*keeper|bus\s+person|bistro|maitre|shoe|residence\s+hall|table\s+games?|captain|life\s+enrichment|animador\w*|filialleiter\w*|dept\.?\s+leader|department\s+leader|mixologist\w*|liquor|mechandise|gallery\s+leader|backroom|cashiers?|loss\s+prevention|asset\s+protection|recreation|fitness|stewards?|guest\s+\w+|busperson",
        r"cocina|cozinha|cuisine|cocineir\w*|cozinheir\w*|garcom|garconete|meser[oa]s?|mozo|atendente\w*|camareir\w*|"
        r"operating\s+partner|overnight\s+task\s+team|caesars\s*-\s*crew|cabin\s+crew|crew\s+member",
        r"barman|kuchen\w*|\w*gastronom\w*|einzelhandel|sprzedawca|kasjer\w*|tienda|loja|negozio|commess[oa]|"
        r"cameriere|cuoco|winkel\w*|kok|horeca|vendeu\w*")),
    ("operations", _words(  # offices, supply, public service
        r"coordinators?|assistants?|clerks?|administrators?|planners?|buyers?|dispatchers?|receptionists?",
        r"bursar|aides?|nominas|commissionaire|fiduciary|government\s+affairs|records\s+management|office\s+boy|kaufmann\w*|office\s+(?:manager|services|support|specialist|staff|executive|associate)|materials|tendering|chaplain|volunteers?|survey\s+participants?|study\s+participants?|studienteilnehmer\w*",
        r"officers?|enforcement|police|firefighters?|correctional|probation|detective|caseworkers?|eligibility|"
        r"public\s+(?:assistance|works|service)|social\s+services|municipal",
        r"auxiliar\w*|auxiliaire\w*|ausiliari\w*|asistent\w*|assistente\w*|assistentin\w*|gestionnaire\s+(?:de\s+)?(?:paie|documentation|portefeuille|copropriete|cas|comptes|administratif|adv)|"
        r"sachbearbeiter\w*|medewerker\w*|recepcionista\w*",
        r"(?:background|complaint|siu|special\s+projects)\s+investigator|security\s+representative|business\s+partner|"
        r"order\s+(?:entry|processing)|processors?|suprimentos|supply\s+management|(?<!field\s)(?<!service\s)representative")),
)


_CJK_TABLES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("finance", re.compile(r"成本控制")),
    ("skilled_trades", re.compile(r"维修员|维修工|操作工|普工|清掃|ドライバー|库控员|調理")),
    ("healthcare", re.compile(r"介護|保育士|フロントデスク")),
)


def occupation_family(folded_title: str) -> Optional[str]:
    """The non-tech family whose words the folded title carries, or None."""
    if _MAY_BE_TECH.search(folded_title) or (_ANALYST.search(folded_title)
                                             and not _NON_TECH_DESK.search(folded_title)):
        return None
    for family, rx in _TABLES:
        if rx.search(folded_title):
            return family
    for family, rx in _CJK_TABLES:
        if rx.search(folded_title):
            return family
    return None
