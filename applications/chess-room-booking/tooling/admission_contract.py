"""Offline admission checks for 13-entity closure, state machines, action audit rules, and bookingIntake."""
import copy
from datetime import date, datetime, timezone
import re


def instant(value):
    if not isinstance(value, str):
        raise ValueError('timestamp must be ISO-8601 string')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp must include UTC offset')
    return parsed.astimezone(timezone.utc)


def validate_contract(entities):
    if isinstance(entities, list):
        entities = {e['name']: e for e in entities}
    required_entities = {
        'merchant', 'store', 'room', 'bookingRule', 'openingException',
        'customerProfile', 'staffAssignment', 'bookingOrder', 'bookingIntake',
        'roomOccupancy', 'orderEvent', 'complaint', 'complaintEntry',
    }
    if set(entities) != required_entities:
        raise ValueError('entity closure mismatch')
    required_assertions = {
        'room': ['store-merchant'],
        'bookingRule': ['store-merchant', 'room-store', 'room-merchant'],
        'openingException': ['store-merchant', 'room-store', 'room-merchant'],
        'staffAssignment': ['stores-merchant'],
        'bookingOrder': ['store-merchant', 'room-store', 'room-merchant', 'customer-subject'],
        'bookingIntake': [
            'store-merchant', 'room-store', 'room-merchant', 'order-merchant-id',
            'order-store-id', 'order-room-id', 'order-start-at', 'order-end-at', 'order-status',
        ],
        'roomOccupancy': [
            'store-merchant', 'room-store', 'room-merchant', 'order-merchant-id',
            'order-store-id', 'order-room-id', 'order-start-at', 'order-end-at',
        ],
        'orderEvent': ['order-status'],
        'complaint': [
            'store-merchant', 'order-merchant-id', 'order-store-id',
            'order-complainant-id', 'order-complainant-subject', 'complainant-subject-match',
        ],
    }
    for name, keys in required_assertions.items():
        rules = entities[name].get('writeRules', {})
        if rules.get('apiVersion') != 'magic.entity-write-rules/v1' or not set(keys) <= {r['key'] for r in rules.get('assertions', [])}:
            raise ValueError('missing required assertion on ' + name)

    intake = entities['bookingIntake']['writeRules']
    store_m = next((a for a in intake.get('assertions', []) if a['key'] == 'store-merchant'), None)
    if not store_m or store_m.get('left') != ['storeId', 'merchantId'] or store_m.get('right') != ['merchantId']:
        raise ValueError('bookingIntake assertion path drift detected')
    expected_checks = {
        'valid-interval', 'pending-hold', 'hold-before-start', 'nonpending-no-hold',
        'active-no-release', 'active-no-reason', 'terminal-release', 'terminal-reason',
        'expired-after-hold', 'historical-after-start', 'intake-key-format',
    }
    if not expected_checks <= {c['key'] for c in intake.get('checks', [])}:
        raise ValueError('bookingIntake writeRules checks drift detected')
    check_map = {c['key']: c for c in intake.get('checks', [])}
    if check_map['pending-hold'].get('when', {}).get('in') != ['pending_confirmation', 'pending_expired']:
        raise ValueError('pending-hold condition drift detected')

    opening_exc = entities['openingException']['writeRules']
    if opening_exc.get('calendarDates') != ['localDate']:
        raise ValueError('openingException calendarDates drift detected')
    if not {'replace-requires-windows', 'close-forbids-windows'} <= {c['key'] for c in opening_exc.get('checks', [])}:
        raise ValueError('openingException writeRules checks drift detected')
    return {
        'entitiesChecked': len(entities),
        'stateEntitiesChecked': sum(1 for e in entities.values() if e.get('writeRules', {}).get('state')),
    }


def _validate_row_rules(row, models, rows):
    entity = models[row['entity']]
    fields = {f['name']: f for f in entity['fields']}
    values = row['values']

    def matches(when):
        if not when:
            return True
        val = values.get(when['field'])
        if 'present' in when:
            return (val is not None) if when['present'] else (val is None)
        return val in when.get('in', [])

    def resolve(model, record, path):
        if not path:
            return [None]
        if isinstance(record, dict) and set(record) == {'$ref'}:
            target_entity, target_values = rows[record['$ref']]
            model = models[target_entity]
            record = target_values
        if path[0] == 'id':
            return [record.get('id', values.get(path[0]))]
        val = record.get(path[0])
        if len(path) == 1:
            return [val]
        if isinstance(val, list):
            result = []
            for item in val:
                result.extend(resolve(model, item, path[1:]))
            return result
        if isinstance(val, dict) and set(val) == {'$ref'}:
            target_entity, target_values = rows[val['$ref']]
            return resolve(models[target_entity], target_values, path[1:])
        return [None]

    for rule in entity.get('writeRules', {}).get('assertions', []):
        if not matches(rule.get('when')):
            continue
        if rule['right'] == ['id']:
            continue
        if len(rule['left']) >= 2 and rule['left'][-1] == 'id':
            # Cross-reference pointing at target primary key cannot be evaluated purely from symbolic $ref values without owner IDs.
            ref_val = values.get(rule['left'][0])
            if isinstance(ref_val, dict) and ref_val.get('$ref') not in rows:
                raise ValueError('unresolved ref in ' + row['key'])
            continue
        right = resolve(entity, values, rule['right'])
        if len(right) != 1 or any(v != right[0] for v in resolve(entity, values, rule['left'])):
            raise ValueError('relationship/snapshot mismatch: ' + row['key'] + '/' + rule['key'])

    for rule in entity.get('writeRules', {}).get('checks', []):
        if not matches(rule.get('when')):
            continue
        v = values.get(rule['field'])
        op = rule['operator']
        if op in ('lt', 'lte'):
            other = values.get(rule['otherField'])
            if v is None or other is None:
                raise ValueError('missing temporal value: ' + rule['key'])
            if fields[rule['field']]['type']['name'] == 'datetime':
                good = instant(v) < instant(other) if op == 'lt' else instant(v) <= instant(other)
            else:
                good = v < other if op == 'lt' else v <= other
        elif op == 'matches':
            good = isinstance(v, str) and re.search(rule['pattern'], v) is not None
        elif op == 'notNull':
            good = v is not None
        elif op == 'null':
            good = v is None
        elif op == 'nonBlank':
            good = isinstance(v, str) and bool(v.strip())
        else:
            raise ValueError('unsupported check operator: ' + op)
        if not good:
            raise ValueError('record check mismatch: ' + row['key'] + '/' + rule['key'])

    for field_name in entity.get('writeRules', {}).get('calendarDates', []):
        v = values.get(field_name)
        if v is not None:
            if not isinstance(v, str) or date.fromisoformat(v).isoformat() != v:
                raise ValueError('invalid calendar date: ' + row['key'] + '.' + field_name)


def _action_owned_fields(rules):
    owned = set()
    for action in rules.get('actions', []):
        for key in ('timeField', 'subjectField'):
            if action.get(key):
                owned.add(action[key])
        for name in action.get('inputFields', []):
            owned.add(name)
    return owned


def _audit_fields(rules):
    audit = rules.get('audit') or {}
    return {
        audit[key]
        for key in ('createdAtField', 'createdByField', 'updatedAtField', 'updatedByField')
        if audit.get(key)
    }


def _computed_fields(rules):
    return {
        comp['targetField']
        for comp in rules.get('computed', [])
        if comp.get('targetField')
    }


def _code_generator_fields(model):
    fields = set()
    for block in model.get('blockInfo', []):
        if block.get('key') != 'codeGenerator':
            continue
        insert_fn = ((block.get('stageInfo') or {}).get('functions') or {}).get('insert') or {}
        bind_field = insert_fn.get('bindField')
        if bind_field:
            fields.add(bind_field)
    return fields


def validate_plan(plan, entities):
    models = {e['name']: e for e in entities}
    validate_contract(models)
    direct_rows = plan.get('directCreates', [])
    action_steps = plan.get('actionSteps', [])
    update_steps = plan.get('updateSteps', [])
    delete_steps = plan.get('deleteSteps', [])
    intake_rows = plan.get('intakeCreates', [])
    rows = {}
    versions = {}

    for row in direct_rows:
        if row['key'] in rows:
            raise ValueError('duplicate plan key: ' + row['key'])
        entity_name = row['entity']
        values = copy.deepcopy(row['values'])
        rules = models[entity_name].get('writeRules', {})
        if rules.get('state'):
            state_field = rules['state']['field']
            initial = rules['state']['initial']
            if state_field in values and values[state_field] != initial:
                raise ValueError(f"create state must equal initial {initial}: {row['key']}")
            values.setdefault(state_field, initial)
        for owned in _action_owned_fields(rules):
            if owned in values and values[owned] is not None:
                raise ValueError(f"action-owned field forbidden on create: {row['key']}.{owned}")
        for audit_field in sorted(_audit_fields(rules)):
            if audit_field in values and values[audit_field] is not None:
                raise ValueError(f"audit field forbidden on create: {row['key']}.{audit_field}")
        for gen_field in sorted(_code_generator_fields(models[entity_name])):
            if gen_field in values and values[gen_field] is not None:
                raise ValueError(f"codeGenerator field forbidden on create: {row['key']}.{gen_field}")
        for comp in rules.get('computed', []):
            if comp.get('op') == 'refCopy':
                target_field = comp['targetField']
                if target_field in values and values[target_field] is not None:
                    raise ValueError(f"refCopy computed field forbidden on create: {row['key']}.{target_field}")
                cur_entity, cur_rec = entity_name, values
                for seg in comp['sourcePath'][:-1]:
                    ref = cur_rec.get(seg)
                    if not isinstance(ref, dict) or ref.get('$ref') not in rows:
                        raise ValueError(f"missing refCopy anchor {seg} on {row['key']}")
                    cur_entity, cur_rec = rows[ref['$ref']]
                values[target_field] = cur_rec.get(comp['sourcePath'][-1])
        rows[row['key']] = (entity_name, values)
        versions[row['key']] = 1
        _validate_row_rules({'key': row['key'], 'entity': entity_name, 'values': values}, models, rows)

    for step in action_steps:
        target_key = step['targetKey']
        if target_key not in rows:
            raise ValueError('unknown action target: ' + target_key)
        entity_name, record = rows[target_key]
        if step['entity'] != entity_name:
            raise ValueError('action entity mismatch: ' + target_key)
        if step['expectedVersion'] != versions[target_key]:
            raise ValueError('action version conflict: ' + target_key)
        rules = models[entity_name].get('writeRules', {})
        state_rule = rules.get('state')
        if not state_rule:
            raise ValueError('entity has no state machine: ' + entity_name)
        rule = next((a for a in rules.get('actions', []) if a['key'] == step['action']), None)
        if not rule:
            raise ValueError(f"unknown action {step['action']} for {entity_name}")
        allowed_from = rule.get('fromStates') or [rule['from']]
        current_state = record.get(state_rule['field'])
        if current_state not in allowed_from:
            raise ValueError(f"illegal transition {current_state} via {step['action']} on {target_key}")
        submitted = step.get('fields', {})
        allowed_inputs = set(rule.get('inputFields', []))
        if set(submitted) != allowed_inputs:
            raise ValueError(f"action input fields must exactly match rule inputFields on {step['action']}")
        for nb in rule.get('nonBlankInputs', []):
            val = submitted.get(nb)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"non-blank action input missing: {nb}")
        record.update(submitted)
        record[state_rule['field']] = rule['to']
        if rule.get('timeField'):
            record[rule['timeField']] = step.get('recordedAt') or record.get('startAt') or '2026-11-01T00:00:00Z'
        if rule.get('subjectField'):
            record[rule['subjectField']] = step.get('actorSubject') or 'apps:operator'
        versions[target_key] += 1

    for step in update_steps:
        target_key = step['targetKey']
        if target_key not in rows:
            raise ValueError('unknown update target: ' + target_key)
        entity_name, record = rows[target_key]
        if step['entity'] != entity_name:
            raise ValueError('update entity mismatch: ' + target_key)
        if step['expectedVersion'] != versions[target_key]:
            raise ValueError('update version conflict: ' + target_key)
        model = models[entity_name]
        caps = {c['key']: c['enabled'] for c in model['serviceExpose']['capabilities']}
        rules = model.get('writeRules', {})
        if not caps.get('update') or rules.get('appendOnly'):
            raise ValueError('update capability disabled on ' + entity_name)
        submitted = step.get('fields', {})
        if not isinstance(submitted, dict) or not submitted:
            raise ValueError('update step requires non-empty fields: ' + step['key'])
        forbidden = (
            {'id', rules.get('versionField', 'version')}
            | set(rules.get('immutable', []))
            | _action_owned_fields(rules)
            | _audit_fields(rules)
            | _computed_fields(rules)
            | _code_generator_fields(model)
        )
        state_rule = rules.get('state')
        if state_rule and not state_rule.get('editableTransitions'):
            forbidden.add(state_rule['field'])
        overlap = set(submitted) & forbidden
        if overlap:
            raise ValueError(f"forbidden update fields on {entity_name}: {sorted(overlap)}")
        record.update(copy.deepcopy(submitted))
        versions[target_key] += 1
        _validate_row_rules({'key': target_key, 'entity': entity_name, 'values': record}, models, rows)

    for step in delete_steps:
        target_key = step['targetKey']
        if target_key not in rows:
            raise ValueError('unknown delete target: ' + target_key)
        entity_name, _record = rows[target_key]
        if step['entity'] != entity_name:
            raise ValueError('delete entity mismatch: ' + target_key)
        if step['expectedVersion'] != versions[target_key]:
            raise ValueError('delete version conflict: ' + target_key)
        model = models[entity_name]
        caps = {c['key']: c['enabled'] for c in model['serviceExpose']['capabilities']}
        if not caps.get('delete') or model.get('writeRules', {}).get('appendOnly'):
            raise ValueError('delete capability disabled on ' + entity_name)
        rows.pop(target_key)
        versions.pop(target_key)

    for row in intake_rows:
        if row['key'] in rows:
            raise ValueError('duplicate intake key: ' + row['key'])
        rows[row['key']] = (row['entity'], copy.deepcopy(row['values']))
        _validate_row_rules(row, models, rows)

    return {
        'directCreatesChecked': len(direct_rows),
        'actionStepsChecked': len(action_steps),
        'updateStepsChecked': len(update_steps),
        'deleteStepsChecked': len(delete_steps),
        'intakeCreatesChecked': len(intake_rows),
        'databaseExecuted': False,
        'liveAccepted': False,
    }
