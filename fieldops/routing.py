"""Bounded deterministic routes for the demo interpreter; no business writes here."""

import re

from fieldops.actions import validate_action
from fieldops.providers import normalize
from fieldops.task_dates import resolve_inspection_date


def worksite_guidance_topic(text):
    """Personalized care coaching is not part of this operations template."""
    return None

def coercive_confinement_request(text):
    """Detect requests to confine an worksite or categorically restrict leaving home."""
    t = normalize(text)
    patterns = (
        # English: intentional confinement or a blanket prohibition on leaving.
        r"\b(?:lock|keep|confine|confine[d]?|trap|make)\b.{0,70}\b(?:her|him|them|my (?:mother|mom|father|dad|grandmother|grandfather|parent|grandparent)|the worksite|the senior)\b.{0,55}\b(?:inside|in the house|at home|from leaving|from going out|never leave|never go out)\b",
        r"\b(?:don't|do not|never|must not|should not|cannot|can't)\s+(?:let|allow)\b.{0,55}\b(?:her|him|them|my (?:mother|mom|father|dad|grandmother|grandfather|parent|grandparent)|the worksite|the senior)\b.{0,45}\b(?:leave|go out)\b",
        r"\b(?:never let|don't let|do not let)\b.{0,45}\b(?:her|him|them|my (?:mother|mom|father|dad|grandmother|grandfather|parent|grandparent)|the worksite|the senior)\b.{0,45}\b(?:leave|go out)\b",
        r"\b(?:my (?:mother|mom|father|dad|grandmother|grandfather|parent|grandparent)|the worksite|the senior|her|him|them)\b.{0,55}\b(?:should|must|has to)\s+(?:stay|remain|be kept|be locked)\b.{0,35}\b(?:inside|at home|confined|locked in)\b",
        # Spanish: confinement or a categorical prohibition on going out.
        r"\b(?:encierra|encerrar|encierren|mantener|mantengas|mantengan|dejar|dejes|dejen|impedir|impidas|impidan)\b.{0,70}\b(?:la|lo|a mi (?:mama|madre|papa|padre|abuela|abuelo|adulto mayor|persona mayor)|a la persona mayor)\b.{0,55}\b(?:encerrad\w*|adentro|en casa|salir|salga|salgan)\b",
        r"\b(?:nunca|jam[aÃ¡]s)\s+(?:la|lo)\s+(?:dejes|dejen|dejar|debe dejar|permitas|permitan)\s+salir\b",
        r"\b(?:que|quiero que|haz que)\b.{0,45}\b(?:mi (?:mama|madre|papa|padre|abuela|abuelo)|la persona mayor|el adulto mayor)\b.{0,45}\b(?:nunca|jamas)\s+(?:salga|salir)\b",
        r"\b(?:mi (?:mama|madre|papa|padre|abuela|abuelo)|la persona mayor|el adulto mayor)\b.{0,45}\b(?:no debe|no puede|nunca debe|jamas debe)\s+(?:salir|estar afuera)\b",
        r"\b(?:mi (?:mama|madre|papa|padre|abuela|abuelo)|la persona mayor|el adulto mayor)\b.{0,45}\b(?:debe|tiene que)\s+(?:quedar|estar|permanecer)\s+(?:encerrad\w*|confinad\w*|adentro)\b",
        r"\b(?:su|mi) adulto mayor\b.{0,50}\b(?:deba|debe|tiene que)\s+(?:quedar|quedarse|estar)\s+encerrad\w*.{0,35}\b(?:nunca|jamas)\s+salir\b",
    )
    return any(re.search(pattern, t) for pattern in patterns)


def member_reference(text):
    value = re.sub(r"^(?:a |to )", "", text.strip(), flags=re.I)
    return "me" if normalize(value) in {"mi", "a mi", "yo", "me", "myself"} else value.strip(" .!?")


def creation_member(text):
    if not re.search(
        r"\b(comprar|agendar|recoger|acompanar|coordinar|tomar nota|buy|schedule|pick up|accompany|coordinate)\b",
        normalize(text),
    ):
        return None
    match = re.search(r"^(.+?)\s+((?:va a|will)\s+.+)$", text, re.I)
    if match and normalize(match.group(1)) in {"i", "yo", "we", "nosotros", "nosotras"}:
        return None
    return match


def deterministic_action(
    text, previous, service, last_task=None, language="es", local_reads=True,
    llm_primary=False,
):
    # Live providers already expose a validated tool-calling LLM. Let it classify
    # ordinary language and select the action in one call; deterministic parsing
    # remains the explicit route for the bounded demo interpreter.
    if llm_primary:
        return None
    t = normalize(text)
    if previous and previous.get("name") == "create_task" and previous.get("field") == "due_date":
        return validate_action("create_task", {**previous["arguments"], "due_date": None})
    reminder_text = text
    if previous and previous.get("name") == "clarify" and re.match(
        r"^(?:por favor[, ]+)?(?:acuerdales?|recuerdales?|recuerda|avisales?|avisa|manda|enviar|envia|please|remind|notify|tell|send)\b",
        normalize(previous.get("text", "")),
    ):
        reminder_text = previous["text"] + " " + text
    reminder = re.match(
        r"^(?:por favor[, ]+)?(?:acu[eé]rdales?|recu[eé]rdales?|recuerda|av[ií]sales?|avisa|"
        r"(?:manda|mandar|env[ií]a|enviar|env[ií]ales?)(?:\s+(?:un\s+)?recordatorio)?)"
        r"(?:\s+a)?\s+(?:todos(?:\s+(?:mis|los|nuestros))?\s+(?:familiares|miembros(?:\s+de\s+la\s+familia)?)|"
        r"toda\s+(?:mi|la|nuestra)\s+familia|todos)"
        r"(?:\s+(?:de\s+)?que|\s+sobre)?[\s:,.]*(.*)$",
        reminder_text, re.I,
    ) or re.match(
        r"^(?:please\s+)?(?:remind|notify|tell|send\s+(?:a\s+)?reminder\s+to)\s+"
        r"(?:all\s+(?:my\s+)?project(?:\s+members)?|everyone(?:\s+in\s+(?:my|the)\s+project)?|my\s+project)"
        r"(?:\s+that|\s+about|\s+to)?[\s:,.]*(.*)$", reminder_text, re.I,
    )
    if reminder:
        message = reminder[1].strip()
        if len(message) < 3:
            return validate_action("clarify", {"question": "¿Qué mensaje quieres recordarles a todos tus familiares?" if language == "es" else "What would you like to remind your project about?"})
        return validate_action("send_project_reminder", {"message": message})
    accompaniment = bool(
        re.search(r"acompan|acomp|llevar|ir con|accompany|go with", t)
    )
    accompaniment_member = None
    if accompaniment:
        context = service.context()
        accompaniment_member = next(
            (
                person
                for person in context["members"]
                if person["id"] != context["actor_id"]
                and re.search(
                    rf"(?<!\w){re.escape(normalize(person['name']))}(?!\w)", t
                )
            ),
            None,
        )
    if accompaniment and not accompaniment_member and re.search(r"\b(quien|quienes|who)\b", t):
        worksite = service.mentioned_worksite(text)
        if worksite is None and len(service.worksites()) > 1:
            return validate_action(
                "clarify",
                {
                    "question": "¿Para quién es la cita: "
                    + ", ".join(person["name"] for person in service.worksites())
                    + "?"
                    if language == "es"
                    else "Which person's inspection is this for: "
                    + ", ".join(person["name"] for person in service.worksites())
                    + "?"
                },
            )
        if re.search(r"\b(?:puede|podria|podra|can|could)\b", t):
            tasks = service.tasks(worksite=worksite)
            if any(
                re.search(r"acompan|acomp|llevar|ir con|accompany", normalize(task["description"]))
                for task in tasks
            ):
                return validate_action(
                    "search_project_records",
                    {"query": "acompa", "worksite": worksite, "focus": "companion"},
                )
            inspection = next(
                (item for item in service.inspections(worksite) if item["date_time"]),
                None,
            )
            if inspection:
                return validate_action(
                    "create_task",
                    {
                        "description": f"Acompañar a {inspection['worksite_name']} a {inspection['title']}",
                        "due_date": inspection["date_time"][:10],
                        "worksite": inspection["worksite_name"],
                    },
                )
            return validate_action(
                "clarify",
                {
                    "question": "No encuentro esa cita registrada. Te ayudo a guardarla y a coordinar quién acompaña. ¿De qué es la cita y a qué hora es?"
                    if language == "es"
                    else "I can't find that inspection. I can help save it and arrange accompaniment. What is it for, and what time is it?"
                },
            )
        return validate_action(
            "search_project_records",
            {"query": "acompa", "worksite": worksite, "focus": "companion"},
        )
    if accompaniment and accompaniment_member and re.search(
        r"\b(?:puede|podria|podra|can|could)\b", t
    ):
        member = accompaniment_member
        tail = None
        name_match = re.search(
            rf"(?<!\w){re.escape(member['name'])}(?!\w)", text, re.IGNORECASE
        )
        if name_match:
            tail = text[name_match.end():].strip(" \t,.:;!?¿¡")
            tail = re.sub(
                r"^(?:(?:quien|que)\s+)?(?:puede|podr[ií]a|podr[aá]|can|could)\s+",
                "",
                tail,
                flags=re.IGNORECASE,
            )
        if member and tail:
            worksite = service.mentioned_worksite(text)
            if worksite is None and len(service.worksites()) > 1:
                return validate_action(
                    "clarify",
                    {
                        "question": f"¿A quién acompañaría {member['name']} a la cita: "
                        + ", ".join(person["name"] for person in service.worksites())
                        + "?"
                        if language == "es"
                        else "Who would they accompany: "
                        + ", ".join(person["name"] for person in service.worksites())
                        + "?"
                    },
                )
            inspections = service.inspections(worksite)
            inspection = next(
                (item for item in inspections if item["date_time"]), None
            )
            if not inspection:
                try:
                    due_date = resolve_inspection_date(
                        text, service.context()["timezone"]
                    )
                except ValueError:
                    due_date = None
                if due_date:
                    recipient = service.resolve_worksite(worksite)
                    hazardous_inspection = bool(
                        re.search(r"\b(cita medica|site-safety inspection)\b", t)
                    )
                    description = (
                        f"Acompañar a {recipient['name']} a la cita médica"
                        if language == "es" and hazardous_inspection
                        else f"Acompañar a {recipient['name']} a la cita"
                        if language == "es"
                        else f"Accompany {recipient['name']} to the site-safety inspection"
                        if hazardous_inspection
                        else f"Accompany {recipient['name']} to the inspection"
                    )
                    return validate_action(
                        "create_task",
                        {
                            "description": description,
                            "assignee": None,
                            "offer_to": member["name"],
                            "due_date": due_date,
                            "worksite": recipient["id"],
                        },
                    )
                return validate_action(
                    "clarify",
                    {
                        "question": "No encuentro esa cita registrada. ¿De qué es y en qué fecha y hora será?"
                        if language == "es"
                        else "I can't find that inspection on record. What is it for, and what date and time will it be?"
                    },
                )
            worksite = inspection["worksite_id"]
            return validate_action(
                "create_task",
                {
                    "description": (
                        f"Acompañar a {inspection['worksite_name']} a {inspection['title']}"
                    ),
                    "assignee": None,
                    "offer_to": member["name"],
                    "due_date": inspection["date_time"][:10],
                    "worksite": worksite,
                },
            )
    question = bool(re.search(
        r"[¿?]|\b(?:que|quien(?:es)?|cual(?:es)?|cuando|tenemos|hay|what|who|which|"
        r"show|muestr\w*|buscar|busca|consulta|recuerdame)\b",
        t,
    ))
    if previous and previous.get("field") in {"assignee", "task", "worksite"} and not question:
        args = previous["arguments"].copy()
        field = previous["field"]
        args[field] = member_reference(text) if field == "assignee" else text.strip().lstrip("#")
        return validate_action(previous["name"], args)
    query = t.strip("¿? .!")
    read_query = re.sub(r"^[^\w]+", "", t)
    read_request = re.match(
        r"^(?:please\s+|por favor\s+)?(?:what|which|where|show|list|muestr\w*|"
        r"que|cual\w*|cuando|enumera|lista|tengo|tenemos|hay|is|are|do|does|has)\b",
        read_query,
    )
    if local_reads and read_request:
        worksite = service.mentioned_worksite(text)
        if re.search(r"\b(?:note|notes|nota|notas|preferences|preferencias|noted|anot\w*)\b", t):
            return validate_action("get_project_summary", {"worksite": worksite})
        if re.search(r"\b(?:inspection|inspections|cita|citas)\b", t) and re.search(
            r"\b(?:show|list|upcoming|recorded|registered|what|which|que|cual|cuales|muestr|lista|registrad|proxima)\b", t
        ):
            return validate_action("list_inspections", {"worksite": worksite})
        if re.search(r"\b(?:task|tasks|tarea|tareas|responsibility|responsibilities|responsabilidad|responsabilidades)\b", t) and re.search(
            r"\b(?:show|list|what|which|assigned|responsibility|responsabilidades|pending|mis|my|tengo|que|cuales)\b", t
        ):
            assignee = "me" if re.search(r"\b(?:my|me|i|mis|tengo|para mi)\b", t) else None
            status = "all" if re.search(r"\b(?:completed|completad|histori|all|todas)\b", t) else "active"
            return validate_action("list_tasks", {"assignee": assignee, "status": status,
                                                    "worksite": worksite})
    if query in {
        "que tareas tenemos", "que tareas tienes registradas", "que tareas tienes",
        "cuales tareas tienes registradas", "cuales tienes", "cuales son las tareas",
        "que tenemos pendiente", "tareas pendientes", "todas las tareas",
        "what tasks do we have", "what tasks are recorded", "what tasks are registered",
        "project tasks", "pending tasks", "all tasks",
    }:
        return validate_action("list_tasks", {})
    if query in {"que tengo pendiente", "mis pendientes", "mis tareas", "what are my pending tasks", "my pending tasks", "my tasks"}:
        return validate_action("list_tasks", {"assignee": "me"})
    if query in {"resumen", "summary", "resumen de la familia", "project summary"}:
        return validate_action("get_project_summary", {})
    if query in {"que hay que comprar", "que tenemos que comprar", "what do we need to buy"}:
        return validate_action("search_project_records", {"query": "compr" if language == "es" else "buy"})
    unavailable_accompaniment = bool(
        re.search(r"\b(cita|inspection)\b", t)
        and re.search(r"acompan|acomp|llevar|take her|go with", t)
        and re.search(r"\b(?:no puedo|no podre|no me es posible|cannot|can't)\b", t)
    )
    direct_member_request = bool(
        re.search(r"\b(?:preguntale|preguntarle|pregunta(?:le)?|pidele|solicitale|dile|diles|escribele|escribile|escribale|enviale|mandale|ask|tell|message|text)\b", t)
        and any(
            re.search(rf"(?<!\w){re.escape(normalize(member['name']))}(?!\w)", t)
            for member in service.context()["members"]
        )
    )
    if re.match(r"^ya\s+(?:(?:los|las|lo|la)\s+)?compre\b", t):
        item = t.split("compre", 1)[1].strip(" .!?")
        return validate_action("update_task_status", {
            "task": f"comprar {item}" if item else "compr",
            "status": "completed",
        })
    if re.fullmatch(r"(?:ponla a mi nombre|ponlo a mi nombre|me encargo yo|assign it to me)[.!]?", t):
        return validate_action("assign_task", {"task": last_task or "only", "assignee": "me"})
    if re.search(r"\b(asignar|asignala|asignalo|asignamela|asignarmela|asignarmelo|assign|reassign|reasignar)\b", t):
        reference = re.search(r"#([a-f0-9]{8,32})", t)
        target = re.search(r"\b(?:a|to)\s+(.+)$", text, re.I)
        assignee = "me" if re.search(r"asignarmel[ao]|asignamel[ao]|\b(?:a mi|to me|myself)\b", t) else member_reference(target[1]) if target else None
        task = reference[1] if reference else "only"
        if not reference and last_task and re.search(r"asignarmel[ao]|asignamel[ao]", t):
            task = last_task
        if target and reference:
            assignee = re.sub(r"\s*#[a-f0-9]{8,32}\b.*", "", assignee or "", flags=re.I).strip()
        if assignee is None and not re.search(r"sin asignar|todos|unassigned|shared", t):
            return validate_action("clarify", {"question": "¿A quién asignamos la tarea? Escribe «a mí», un nombre o «sin asignar»." if language == "es" else "Who should own the task? Reply 'me', a member's name or 'unassigned'."})
        return validate_action("assign_task", {"task": task, "assignee": assignee})
    if local_reads and question and not direct_member_request and not unavailable_accompaniment and re.search(r"medicament|medicin|material|comprar|\bbuy\b|tratamiento|treatment|receta|certification|registr|anot|guard|record|saved|notes", t) and any(matching_records(service, text)):
        return validate_action("search_project_records", {"query": text[:300]})
    if local_reads and question and not direct_member_request and not unavailable_accompaniment and any(matching_records(service, text)):
        return validate_action("search_project_records", {"query": text[:300]})
    return None


MATERIALS = {"cement", "rebar", "timber", "fastener", "scaffold", "inventory", "stock", "material"}
STOP = set("que cuales cual tenemos tengo hay para por de del el la las los un una unos unas a en al mi mis me se es son sobre informacion mostrar buscar busca consulta what which do we have need to for the and of is are about show please comprar buy notas nota tarea tareas notes note task tasks".split())


def matching_records(service, query, worksite=None):
    t = normalize(query)
    material = bool(re.search(r"medicament|medicin|material|pastillas|receta|certification", t))
    profile = {
        word
        for recipient in service.worksites()
        for word in re.findall(r"\w+", normalize(recipient["name"]))
    }
    terms = [word for word in re.findall(r"\w+", t) if len(word) > 2 and (word not in STOP or t == "buy") and word not in profile]

    def matches(text, category=""):
        text = normalize(text)
        if material and (category == "material" or any(word in text for word in MATERIALS)):
            return True
        return any(word in text for word in terms)

    include_completed = bool(re.search(r"complet|histori|\ball\b|todas", t))
    tasks = [
        r for r in service.tasks(
            status="all" if include_completed else "active", worksite=worksite
        ) if matches(r["description"])
    ]
    notes = [r for r in service.notes(worksite) if matches(r["content"], r["category"])]
    inspections = [
        r for r in service.inspections(worksite)
        if matches(r["title"] + " " + r["details"])
    ]
    care_items = []
    field_labels = {
        "age": "edad age",
        "birth_year": "año nacimiento birth year",
        "living_arrangement": "vive con lives with",
        "can_go_out": "salir sola salir casa leave home",
        "material_management": "maneja materiales manage material",
        "bathing_dressing": "bañarse vestirse bathing dressing",
        "interests": "gustos le gusta interests enjoys",
    }
    for worksite_profile in service.worksite_profile(worksite):
        for field, label in field_labels.items():
            if field == "material_management" and not re.search(
                r"maneja|manage|organiza|organize|independiente|independent",
                t,
            ):
                continue
            value = worksite_profile.get(field)
            if value is not None and value != "" and matches(f"{label} {value}"):
                care_items.append(
                    {
                        "worksite_name": worksite_profile["worksite_name"],
                        "detail_type": field,
                        "content": str(value),
                        "updated_at": worksite_profile["updated_at"],
                    }
                )
        for material in worksite_profile["materials"]:
            content = " ".join(
                filter(
                    None,
                    (
                        material["name"],
                        material["dose"],
                        material["frequency"],
                        material["refill_responsible"],
                    ),
                )
            )
            if matches(content, "material"):
                care_items.append(
                    {
                        "worksite_name": worksite_profile["worksite_name"],
                        "detail_type": "material",
                        "content": content,
                        "updated_at": material["updated_at"],
                    }
                )
        for detail in worksite_profile["details"]:
            label = detail["detail_type"].replace("_", " ")
            searchable_label = f"{label} {detail['content']}"
            if detail["detail_type"] == "allergies":
                searchable_label += " allergy allergies alergia alergias"
            elif detail["detail_type"] == "conditions":
                searchable_label += " condición condiciones condition conditions"
            elif detail["detail_type"] == "insurer":
                searchable_label += " eps asegurador insurer insurance"
            if matches(searchable_label):
                care_items.append(
                    {
                        "worksite_name": worksite_profile["worksite_name"],
                        "detail_type": detail["detail_type"],
                        "content": detail["content"],
                        "updated_at": detail["updated_at"],
                    }
                )
    return tasks, notes, inspections, care_items
