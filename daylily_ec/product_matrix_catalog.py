"""Read-only navigation of the registered condition/recipe/execution graph."""
from __future__ import annotations


def _catalog_build_view(registry, build):
    """Select the release-specific relationships while retaining historical evidence."""
    recipes = {}
    build_bound = set()
    for key, value in registry['recipes'].items():
        recipe_build = (value.get('configuration') or {}).get('dyec_version')
        if recipe_build:
            build_bound.add(key)
        if not recipe_build or recipe_build == build:
            recipes[key] = value

    conditions = {}
    for key, value in registry['conditions'].items():
        links = value.get('recipe_ids', [])
        if build_bound.intersection(links):
            links = [link for link in links if link in recipes]
            if not links and not value['contribution_ids']:
                continue
            current = value['current_release']
            if current.get('catalog_bundle') and any(link in build_bound for link in links):
                current = {**current, 'catalog_bundle': build}
            value = {**value, 'recipe_ids': links, 'current_release': current}
        conditions[key] = value

    commands = {}
    for key, value in registry['commands'].items():
        links = value.get('recipe_ids', [])
        if build_bound.intersection(links):
            links = [link for link in links if link in recipes]
            if not links:
                continue
            condition_ids = [condition for condition in value['condition_ids'] if condition in conditions]
            value = {**value, 'recipe_ids': links, 'condition_ids': condition_ids}
        commands[key] = value

    summary = {**registry['summary'], 'conditions': len(conditions), 'recipes': len(recipes)}
    return {**registry, 'conditions': conditions, 'recipes': recipes, 'commands': commands, 'summary': summary}


def select_registry(registry, *, build, condition=None, recipe=None, execution=None, command=None):
    all_recipes = registry['recipes']
    registry = _catalog_build_view(registry, build)
    if sum(value is not None for value in (condition, recipe, execution, command)) > 1:
        raise ValueError('Select exactly one condition, recipe, execution or family')
    if not any(value is not None for value in (condition, recipe, execution, command)):
        return {key: registry[key] for key in ('schema','section','source_publication','source_commit','summary','commands','policy','old_gap_dispositions')} | {
            'conditions': {key: {'condition_id':key, 'configuration': value['observed_configuration'].get('fields', {}),
                                'contribution_ids':value['contribution_ids'], 'current_release':value['current_release'],
                                **({'recipe_ids': value['recipe_ids']} if 'recipe_ids' in value else {})}
                           for key,value in registry['conditions'].items()},
            'recipe_ids': list(registry['recipes']), 'execution_ids': list(registry['executions']),
            'prepared_commands': registry['prepared_commands'], 'external_comparators':registry['external_comparators']}

    conditions, recipes, executions, contributions = (registry[name] for name in ('conditions','recipes','executions','contributions'))
    selected_conditions, selected_recipes, selected_executions, selected_contributions = set(), set(), set(), set()
    if condition is not None:
        if condition not in conditions: raise ValueError(f'Unknown product-matrix condition: {condition}')
        selected_conditions.add(condition)
        selected_recipes.update(conditions[condition].get('recipe_ids', []))
        selected_contributions.update(conditions[condition]['contribution_ids'])
    elif recipe is not None:
        if recipe not in recipes: raise ValueError(f'Unknown recipe: {recipe}')
        selected_recipes.add(recipe)
        selected_conditions.update(recipes[recipe].get('condition_ids', []))
        selected_executions.update(key for key,value in executions.items() if value['recipe_id']==recipe)
    elif execution is not None:
        if execution not in executions: raise ValueError(f'Unknown execution: {execution}')
        selected_executions.add(execution)
    else:
        family=registry['commands'].get(command)
        if family is None:
            prepared=registry['prepared_commands'].get(command)
            if prepared is None: raise ValueError(f'Unknown product_matrix family/prepared command: {command}')
            return {**registry,'source_documents':{},'conditions':{},'recipes':{},'executions':{},'contributions':{},'commands':{},'prepared_commands':{command:prepared}}
        selected_conditions.update(family['condition_ids'])
        selected_recipes.update(family.get('recipe_ids', []))
        for key in selected_conditions:
            selected_contributions.update(conditions[key]['contribution_ids'])
            selected_recipes.update(conditions[key].get('recipe_ids', []))
    for key in selected_contributions: selected_executions.update(contributions[key]['execution_ids'])
    for key,value in contributions.items():
        if selected_executions.intersection(value['execution_ids']): selected_contributions.add(key)
    for key in selected_executions:
        selected_recipes.add(executions[key]['recipe_id'])
        selected_conditions.update(executions[key]['condition_ids'])
    selected_documents = {contributions[k]['source_record']['document_id'] for k in selected_contributions}
    selected_documents.update(executions[k]['native_record']['document_id'] for k in selected_executions)
    documents = {key:{k:v for k,v in registry['source_documents'][key].items() if k != 'content'} for key in selected_documents}
    return {**registry, 'source_documents':documents, 'native_record_access':'Original content retained once in packaged registry source_documents; references use exact JSON pointers', 'conditions':{k:conditions[k] for k in sorted(selected_conditions)},
            'recipes':{k:all_recipes[k] for k in sorted(selected_recipes)},
            'executions':{k:executions[k] for k in sorted(selected_executions)},
            'contributions':{k:contributions[k] for k in sorted(selected_contributions)},
            'selection':{'condition':condition,'recipe':recipe,'execution':execution,'command':command}}
