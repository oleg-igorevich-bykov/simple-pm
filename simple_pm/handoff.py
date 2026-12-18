"""Coordinate work on one Windows profile. Plane remains the task tracker."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import re
import sqlite3
from uuid import UUID, uuid4


STATE_GROUPS = {'In Progress': 'started', 'Needs Clarification': 'unstarted', 'Waiting': 'unstarted', 'Paused': 'unstarted'}


def state_map(plane, root):
    return {row['id']: row for row in plane.listing(root + 'states/')}


def state_id(states, name):
    matches = [key for key, row in states.items() if row['name'] == name]
    if len(matches) != 1:
        raise ValueError(f'Настройте состояние Plane «{name}» после согласования. Требуется одно состояние.')
    return matches[0]


def assignees(card):
    return sorted(str(entry.get('id') if isinstance(entry, dict) else entry) for entry in card.get('assignees') or [])


def pending_dependencies(plane, path, project, states, previous=()):
    dependencies = []
    relations = plane.request('GET', path + 'relations/')
    if not isinstance(relations.get('blocked_by'), list):
        raise ValueError('Plane не подтвердил список блокирующих карточек')
    targets = {(str(UUID(relation.get('project_id') or project)), str(UUID(relation['issue_id'])))
               for relation in relations['blocked_by']}
    targets.update((row['project'], row['item']) for row in previous)
    for blocker_project, blocker_id in sorted(targets):
        root = f'projects/{blocker_project}/'
        blocker = plane.request('GET', root + f'work-items/{blocker_id}/')
        blocker_states = states if blocker_project == project else state_map(plane, root)
        if blocker_states.get(blocker['state'], {}).get('group') != 'completed':
            dependencies.append({'project': blocker_project, 'item': blocker_id})
    return sorted(dependencies, key=lambda row: (row['project'], row['item']))


def card_context(card):
    return {'state': card['state'], 'version': card_versions(card), 'owners': assignees(card),
            'labels': sorted(card.get('labels') or [])}


def write_state(plane, path, original, payload):
    """Confirm an already delivered update or perform one guarded write."""
    card = plane.request('GET', path)
    live = card_context(card)
    expected = dict(original, state=payload['state'], labels=payload.get('labels', original['labels']))
    if live != expected:
        if live != original:
            raise ValueError('Состояние, версия, исполнитель или метки карточки изменились')
        plane.request('PATCH', path, payload)
        if card_context(plane.request('GET', path)) != expected:
            raise ValueError('Plane не подтвердил изменение состояния')


def record_transition(conn, key, plane, path, journal, event):
    pending = dict(event, action='pending-state', next_action=event['action'])
    if not journal or journal[-1] != pending:
        save(conn, key, [*journal, pending])
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
    else:
        journal = journal[:-1]
    if load(conn, key)[-1] != pending:
        raise ValueError('Состояние уже обрабатывает другой клиент. Перечитайте историю.')
    write_state(plane, path, event['original'], event['payload'])
    confirmed = {name: value for name, value in event.items() if name not in {'original', 'payload'}}
    save(conn, key, [*journal, confirmed])
    return confirmed


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS handoffs (
            workspace TEXT, project TEXT, item TEXT, journal TEXT NOT NULL,
            PRIMARY KEY (workspace, project, item))""")
        yield conn


def load(conn, key):
    row = conn.execute("SELECT journal FROM handoffs WHERE workspace=? AND project=? AND item=?", key).fetchone()
    return json.loads(row[0]) if row else []


def save(conn, key, history):
    conn.execute("INSERT OR REPLACE INTO handoffs VALUES (?, ?, ?, ?)", (*key, json.dumps(history)))


def card_versions(card):
    description = re.sub(r"<[^>]*>", " ", card.get("description_html") or "") or card.get("description_stripped") or ""
    return re.findall(r"(?<!\S)Plan-Version:\s*([A-Za-z0-9._-]+)(?!\S)", description)


def managed_status_change(conn, key, card, target):
    journal = load(conn, key)
    if (journal and journal[-1]['action'] != 'finish') or (card_versions(card) and target in STATE_GROUPS):
        raise ValueError("Для этой карточки используется журнал запусков")


def authorize_assignee(card, authorization):
    selected = assignees(card)
    if selected and (not authorization or authorization.get('plane_actor') not in selected):
        raise ValueError('Текущий исполнитель Plane не совпадает с доверенным исполнителем')


def lifecycle(conn, key, plane, client, args, authorization, journal, path, card, states):
    action = args['action']
    last = journal[-1] if journal else None
    context = card_context(card)
    state = states.get(context['state'], {}).get('name')
    if not last or not authorization or not authorization.get('approved'):
        raise ValueError('Требуется подтверждённое выполнение карточки')
    if last['client'] != client or last['version'] != args['version'] or last['revision'] != args['revision']:
        raise ValueError('Версия, ревизия или владелец выполнения изменились')
    if last['action'] == 'pending-state':
        known = (action == last['intent'] and (args.get('request_id') == last.get('request_id') or
                 args.get('run_id') == last.get('run_id')))
        if not known and not (action == 'reconcile' and last['next_action'] in {'waiting', 'start'}):
            raise ValueError('Сначала сверьте предыдущее изменение карточки')
        if last['next_action'] == 'paused' and not authorization.get('owner'):
            raise ValueError('Ручная пауза доступна только владельцу')
        if last.get('resume_from_waiting'):
            if state not in {'Waiting', 'In Progress'}:
                raise ValueError('Более позднее решение изменило состояние ожидавшей карточки')
            blockers = pending_dependencies(plane, path, key[1], states, last['confirmed_dependencies'])
            if blockers:
                if state != 'Waiting':
                    raise ValueError('После возобновления появились блокеры. Проверьте действующий запуск.')
                return dict(last, action='waiting', dependencies=blockers)
        event = {key: value for key, value in last.items() if key != 'next_action'} | {'action': last['next_action']}
        return record_transition(conn, key, plane, path, journal, event)
    waiting_retry = (action in {'wait', 'resume'} and last['action'] == 'waiting' and last.get('intent') == action and
                     args.get('request_id') == last.get('request_id'))
    if action in {'reconcile', 'start'} or waiting_retry:
        if last['action'] != 'waiting' or (action == 'start' and last.get('request_id') != args.get('request_id')):
            return {'action': 'unchanged', 'state': state}
        if state != 'Waiting' or last['owners'] != context['owners']:
            raise ValueError('Ожидающая задача изменилась. Автоматическое возобновление запрещено.')
        dependencies = pending_dependencies(plane, path, key[1], states, last.get('dependencies', []))
        if dependencies:
            return dict(last, dependencies=dependencies)
        event = dict(last, action='start', dependencies=[], original=context, resume_from_waiting=True,
                     confirmed_dependencies=last.get('dependencies', []), payload={'state': state_id(states, 'In Progress')})
        return record_transition(conn, key, plane, path, journal, event)
    if args.get('run_id') != last.get('run_id'):
        raise ValueError('Укажите текущий идентификатор запуска')
    if last.get('intent') == action and last.get('request_id') == args.get('request_id') and last.get('request_id'):
        target = {'stopped': 'Needs Clarification', 'paused': 'Paused', 'start': 'In Progress', 'waiting': 'Waiting'}.get(last['action'])
        if state != target or last.get('owners') != context['owners']:
            raise ValueError('После подтверждённой передачи состояние или исполнитель изменились')
        return last
    if action == 'resume':
        if not authorization.get('owner') or last['action'] not in {'paused', 'stopped'} or state not in {'Paused', 'Needs Clarification'}:
            raise ValueError('Возобновление паузы или блокера требует решения владельца и прежнего запуска')
        dependencies = pending_dependencies(plane, path, key[1], states)
        outcome, target = ('waiting', 'Waiting') if dependencies else ('start', 'In Progress')
    elif action == 'wait':
        if state != 'In Progress' or last['action'] != 'start':
            raise ValueError('Проверить ожидание можно только для текущего выполнения')
        dependencies = pending_dependencies(plane, path, key[1], states)
        if not dependencies:
            raise ValueError('Plane не подтвердил наличие блокирующих карточек')
        outcome, target = 'waiting', 'Waiting'
    else:
        if action == 'pause' and not authorization.get('owner'):
            raise ValueError('Ручная пауза доступна только владельцу')
        if state not in {'In Progress', 'Waiting'} or last['action'] not in {'start', 'waiting'}:
            raise ValueError('Поставить на паузу или остановить можно только текущее выполнение')
        dependencies = []
        outcome, target = ('paused', 'Paused') if action == 'pause' else ('stopped', 'Needs Clarification')
    reason = args.get('reason', '').strip()
    if not reason:
        raise ValueError('Укажите причину остановки, паузы или возобновления')
    event = dict(last, action=outcome, intent=action, reason=reason, request_id=str(UUID(args['request_id'])),
                 dependencies=dependencies, owners=context['owners'], original=context,
                 payload={'state': state_id(states, target)})
    return record_transition(conn, key, plane, path, journal, event)


def operate(conn, key, plane, client, args, authorization=None):
    workspace, project, item = key
    journal = load(conn, key)
    last = journal[-1] if journal else None
    action = args["action"]
    if action == "history":
        return {"history": [{k: v for k, v in e.items() if k not in {"run_id", "request_id", "payload"}} for e in journal]}
    if action not in {'start', 'transfer', 'finish', 'stop', 'wait', 'pause', 'resume', 'reconcile'}:
        raise ValueError("Неизвестное действие")
    repo_revision = args["revision"]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", repo_revision):
        raise ValueError("Требуется полный SHA коммита")
    version = args["version"]
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", version):
        raise ValueError("Некорректная версия")
    root = f"projects/{project}/"
    path = f"{root}work-items/{item}/"
    card = plane.request("GET", path)
    versions = card_versions(card)
    if action != "finish" and versions != [version]:
        raise ValueError("Карточка должна содержать точную утверждённую версию")
    states = state_map(plane, root)
    state = states.get(card["state"], {}).get("name")
    authorize_assignee(card, authorization)
    if last and last["action"] != "finish" and last["version"] != version:
        raise ValueError("Версия не совпадает с журналом передачи")
    if action in {'stop', 'wait', 'pause', 'resume', 'reconcile'} or (last and last['action'] in {'waiting', 'pending-state'} and action == 'start'):
        return lifecycle(conn, key, plane, client, args, authorization, journal, path, card, states)
    if action == "start":
        request_id = str(UUID(args["request_id"]))
        pending = last and last["action"] == "pending"
        if pending:
            if (last["request_id"], last["client"], last["revision"], last["role"]) != (
                request_id, client, repo_revision, args["role"].strip()
            ):
                raise ValueError("Ожидается сверка прерванного запуска первоначальным клиентом")
            reservation = last
            journal = journal[:-1]
            last = journal[-1] if journal else None
        elif last and last["action"] == "start" and last["request_id"] == request_id:
            if (last["client"], last["revision"], last["role"], state) != (client, repo_revision, args["role"].strip(), "In Progress"):
                raise ValueError("Запрос не совпадает с уже зарегистрированным запуском")
            return {k: v for k, v in last.items() if k != "request_id"}
        elif any(row.get("request_id") == request_id for row in journal):
            raise ValueError("Идентификатор запроса уже использован")
        transfer = last and last["action"] == "transfer"
        if last and last["action"] != "finish" and (not transfer or last["recipient"] != client):
            raise ValueError("Работа уже занята или адресована другому клиенту")
        allowed_states = {"In Progress"} if transfer else {"Approved / Ready"}
        if not transfer and authorization and authorization.get('approved'):
            allowed_states |= {'Backlog', 'Todo', 'To Do'}
        if pending:
            allowed_states.add("In Progress")
        if state not in allowed_states:
            raise ValueError("Состояние карточки не разрешает запуск")
        if transfer and last["revision"] != repo_revision:
            raise ValueError("Ревизия не совпадает с переданным коммитом")
        dependencies = pending_dependencies(plane, path, project, states)
        role = args["role"].strip()
        if not role or len(role) > 80:
            raise ValueError("Укажите роль")
        event = {"number": last["number"] + 1 if last else 1, "run_id": str(uuid4()), "role": role, "request_id": request_id}
        active = state_id(states, 'In Progress')
        if dependencies and not pending:
            if not authorization or not authorization.get('approved'):
                raise ValueError('Есть незавершённая блокирующая задача')
            event.update(action='waiting', intent='start', client=client, revision=repo_revision, version=version,
                         reason='Незавершённые зависимости Plane', dependencies=dependencies,
                         owners=assignees(card), original=card_context(card), payload={'state': state_id(states, 'Waiting')})
            return record_transition(conn, key, plane, path, journal, event)
        if dependencies:
            raise ValueError('Во время незавершённого запуска появилась блокирующая задача')
        labels = list(plane.listing(root + "labels/"))
        role_names = {"планировщик", "разработчик", "тестировщик"}
        client_name = {"codex": "Codex", "opencode": "OpenCode"}[client]
        managed = {row["id"] for row in labels if row["name"] in {
            f"{name} · {label_role}" for name in ("Codex", "OpenCode") for label_role in role_names}}
        target = next((row["id"] for row in labels if row["name"] == f"{client_name} · {role}"), None)
        payload = {"state": active}
        if target:
            payload["labels"] = sorted((set(card.get("labels") or []) - managed) | {target})
        if pending:
            event["run_id"] = reservation["run_id"]
            if payload != reservation["payload"]:
                raise ValueError("Метки или состояние изменились во время сверки запуска")
            if 'original' in reservation:
                write_state(plane, path, reservation['original'], payload)
                card = plane.request('GET', path)
            elif state != 'In Progress':
                raise ValueError('У предыдущего запуска нет подтверждённого исходного состояния')
        else:
            save(conn, key, [*journal, dict(event, action="pending", client=client, revision=repo_revision,
                                           version=version, payload=payload, original=card_context(card))])
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            current = load(conn, key)[-1]
            if current["action"] != "pending" or current["request_id"] != request_id:
                raise ValueError("Запрос уже обработан. Перечитайте историю")
            latest = plane.request("GET", path)
            if (latest["state"] != card["state"] or card_versions(latest) != versions
                    or set(latest.get("labels") or []) != set(card.get("labels") or []) or
                    assignees(latest) != assignees(card)):
                raise ValueError("Карточка изменилась во время регистрации запуска")
            card = latest
        if card["state"] != active or (target and set(card.get("labels") or []) != set(payload["labels"])):
            plane.request("PATCH", path, payload)
        updated = plane.request("GET", path)
        if updated["state"] != active or (target and set(updated.get("labels") or []) != set(payload["labels"])):
            raise ValueError("Plane не подтвердил старт")
    else:
        if state != "In Progress" or not last or last["action"] != "start" or last["client"] != client or last["run_id"] != args.get("run_id"):
            raise ValueError("Запуск завершён или принадлежит другому исполнителю")
        result, next_step = (args[name].strip() for name in ("result", "next_step"))
        if not result or not next_step:
            raise ValueError("Укажите результат и следующий шаг")
        event = {"number": last["number"], "role": last["role"],
                 "result": result, "next_step": next_step}
        if action == "transfer":
            recipient = args["recipient"]
            if recipient not in {"codex", "opencode"} - {client}:
                raise ValueError("Укажите другой клиент")
            event["recipient"] = recipient
        elif plane.request("GET", path)["state"] != card["state"]:
            raise ValueError("Plane не подтвердил состояние карточки")
    event.update(action=action, client=client, version=version, revision=repo_revision,
                 time=datetime.now(timezone.utc).isoformat())
    save(conn, key, [*journal, event])
    return {k: v for k, v in event.items() if k != "request_id"}
