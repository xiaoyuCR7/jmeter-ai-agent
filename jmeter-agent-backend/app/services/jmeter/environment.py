"""The project's active environment, applied to the copy of a plan a run executes.

The plan file itself never changes. In the run's copy:

- requests aimed at the host of any environment of the project (or, when the plan talks to a
  single host, at that host) go to the active environment's base URL instead;
- the environment's headers are sent with every request, replacing a plan header of the same name;
- the environment's variables are defined last, so they win over the plan's own.

What the environment added carries a ``[环境`` name, so applying again (a rerun of a snapshot)
replaces it. Secret values sit in their own ``[环境·敏感]`` elements and are masked in the
copy once the run is over.
"""
import xml.etree.ElementTree as ET
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from app.models.schemas import SECRET_MASK
from app.core.text import tr

MARK = '[环境'
SECRET_MARK = '[环境·敏感]'
_DEFAULT_PORTS = {'http': '80', 'https': '443'}


class ProductionRunNeedsConfirmation(ValueError):
    """A run against an environment marked production waits for an explicit yes."""

    def __init__(self, environment: str, base_url: str, threads: int):
        self.environment, self.base_url, self.threads = environment, base_url, threads
        super().__init__(tr(
            f'环境「{environment}」标记为生产环境（{base_url or "未设地址"}），'
            f'这次运行共 {threads} 个线程，需要确认后才会开始。',
            f'Environment "{environment}" is marked as production ({base_url or "no address set"}); this run '
            f'has {threads} threads and starts only once you confirm it.'))


def _origin(base_url: str) -> Optional[dict]:
    if not base_url:
        return None
    parts = urlsplit(base_url if '://' in base_url else 'https://' + base_url)
    if not parts.hostname:
        return None
    scheme = parts.scheme or 'https'
    try:
        port = str(parts.port or '')
    except ValueError:
        return None
    return {'protocol': scheme, 'domain': parts.hostname.lower(),
            'port': '' if port == _DEFAULT_PORTS.get(scheme) else port, 'path': parts.path.rstrip('/')}


def _prop(element, name):
    return next((child for child in element if child.get('name') == name), None)


def _text(element, name) -> str:
    prop = _prop(element, name)
    return (prop.text or '').strip() if prop is not None else ''


def _set(element, name, value):
    prop = _prop(element, name)
    if prop is None:
        prop = ET.SubElement(element, 'stringProp', name=name)
    prop.text = value


def _string(parent, name, value):
    ET.SubElement(parent, 'stringProp', name=name).text = value


def _headers_element(name, headers: dict):
    element = ET.Element('HeaderManager', guiclass='HeaderPanel', testclass='HeaderManager',
                         testname=name, enabled='true')
    collection = ET.SubElement(element, 'collectionProp', name='HeaderManager.headers')
    for key, value in headers.items():
        entry = ET.SubElement(collection, 'elementProp', name='', elementType='Header')
        _string(entry, 'Header.name', key)
        _string(entry, 'Header.value', value)
    return element


def _variables_element(name, variables: dict):
    element = ET.Element('Arguments', guiclass='ArgumentsPanel', testclass='Arguments',
                         testname=name, enabled='true')
    collection = ET.SubElement(element, 'collectionProp', name='Arguments.arguments')
    for key, value in variables.items():
        entry = ET.SubElement(collection, 'elementProp', name=key, elementType='Argument')
        _string(entry, 'Argument.name', key)
        _string(entry, 'Argument.value', value)
        _string(entry, 'Argument.metadata', '=')
    return element


def _top_tree(root):
    """The hashTree holding the test plan's children."""
    outer = root.find('hashTree')
    if outer is None:
        raise ValueError('JMX has no test plan')
    children = list(outer)
    for index, child in enumerate(children):
        if child.tag == 'TestPlan' and index + 1 < len(children) and children[index + 1].tag == 'hashTree':
            return children[index + 1]
    raise ValueError('JMX has no test plan')


def _remove_marked(tree):
    """Elements an earlier application added, each with the hashTree that follows it."""
    children = list(tree)
    for index, child in enumerate(children):
        if (child.get('testname') or '').startswith(MARK):
            tree.remove(child)
            if index + 1 < len(children) and children[index + 1].tag == 'hashTree':
                tree.remove(children[index + 1])


def _retarget_hosts(root, target: dict, known: list[dict]) -> tuple[list[str], Optional[str]]:
    http = [element for element in root.iter() if _prop(element, 'HTTPSampler.domain') is not None]
    hosts = {}
    path_hosts = {}
    for element in http:
        domain = _text(element, 'HTTPSampler.domain').lower()
        if domain and '${' not in domain:
            hosts.setdefault(domain, []).append(element)
        raw_path = _text(element, 'HTTPSampler.path').strip()
        if raw_path.lower().startswith(('http://', 'https://')):
            parts = urlsplit(raw_path)
            path_host = (parts.hostname or '').lower()
            if path_host and '${' not in path_host:
                path_hosts.setdefault(path_host, []).append((element, parts))
    all_hosts = set(hosts) | set(path_hosts)
    matched = {domain: next(origin for origin in known if origin['domain'] == domain)
               for domain in all_hosts if any(origin['domain'] == domain for origin in known)}
    if not matched and len(all_hosts) == 1:
        matched = {next(iter(all_hosts)): None}  # One host only: that is the system under test.
    if not matched:
        return [], (tr('计划访问多个主机，没有一个是项目环境里的地址，请求地址保持不变',
                       "The plan calls several hosts and none is one of the project's environment addresses; "
                       'request addresses were left as they are') if all_hosts else
                    tr('计划里没有写死主机，请求地址保持不变',
                       'The plan names no host itself; request addresses were left as they are'))
    for domain, origin in matched.items():
        old_path = origin['path'] if origin else ''
        for element in hosts.get(domain, ()):
            _set(element, 'HTTPSampler.protocol', target['protocol'])
            _set(element, 'HTTPSampler.domain', target['domain'])
            _set(element, 'HTTPSampler.port', target['port'])
        for element, parts in path_hosts.get(domain, ()):
            target_host = f"[{target['domain']}]" if ':' in target['domain'] else target['domain']
            netloc = f"{target_host}:{target['port']}" if target['port'] else target_host
            new_path = parts.path
            if old_path and old_path != target['path'] and (
                new_path == old_path or new_path.startswith(old_path + '/')
            ):
                new_path = target['path'] + new_path[len(old_path):]
            _set(
                element,
                'HTTPSampler.path',
                urlunsplit((target['protocol'], netloc, new_path, parts.query, parts.fragment)),
            )
        if old_path and old_path != target['path']:
            # Requests that inherit this host from the defaults keep their own path; swap its prefix.
            for element in http:
                if _text(element, 'HTTPSampler.domain').lower() in ('', target['domain']):
                    path = _text(element, 'HTTPSampler.path')
                    if path == old_path or path.startswith(old_path + '/'):
                        _set(element, 'HTTPSampler.path', target['path'] + path[len(old_path):])
    return sorted(matched), None


def _override_plan_headers(root, names: set[str]) -> int:
    removed = 0
    for manager in root.iter('HeaderManager'):
        if (manager.get('testname') or '').startswith(MARK):
            continue
        for collection in manager.iter('collectionProp'):
            for entry in list(collection):
                if _text(entry, 'Header.name').lower() in names:
                    collection.remove(entry)
                    removed += 1
    return removed


def _sync_pinned_dns_for_retargeted_plan(
    root,
    tree,
    target: dict,
    raw_base_url: str,
    hosts_replaced: list[str],
) -> None:
    """Keep MCP / pinned-DNS JMX plans bound to validated non-metadata IPs after environment retargeting.

    Updates only entries belonging to ``hosts_replaced`` and preserves static mappings and resolver
    settings for any unrelated hosts in the plan.
    """
    import ipaddress

    dns_managers = [el for el in root.iter('DNSCacheManager')]
    has_pinned_dns = any(
        _text(el, 'DNSCacheManager.isCustomResolver').lower() == 'true'
        for el in dns_managers
    )
    is_mcp_plan = has_pinned_dns or any(
        el.tag == 'TestPlan' and 'MCP Streamable-HTTP' in _text(el, 'TestPlan.comments')
        for el in root.iter()
    )
    if not is_mcp_plan:
        return

    from app.services.engines.async_stream_engine import resolve_and_validate_stream_target_url
    from app.services.jmeter.mcp_template import _add_dns_cache_manager, _is_ip_literal

    normalized_base_url = raw_base_url if '://' in raw_base_url else f"{target['protocol']}://{raw_base_url}"
    _, validated_ips = resolve_and_validate_stream_target_url(normalized_base_url)
    replaced_set = {h.strip().lower() for h in hosts_replaced if h}
    domain = target['domain']
    chosen_ip: Optional[str] = None
    if not _is_ip_literal(domain) and validated_ips:
        ipv4 = [ip for ip in validated_ips if ipaddress.ip_address(ip).version == 4]
        chosen_ip = ipv4[0] if ipv4 else validated_ips[0]

    top_level_dns = {el for el in list(tree) if el.tag == 'DNSCacheManager'}
    has_top_level_pin = False
    has_scoped_enabled_dns = False
    top_level_non_custom: list[ET.Element] = []
    for dns in dns_managers:
        if (dns.get('enabled') or '').strip().lower() == 'false':
            continue
        is_custom = _text(dns, 'DNSCacheManager.isCustomResolver').lower() == 'true'
        if dns not in top_level_dns:
            has_scoped_enabled_dns = True
        elif not is_custom:
            top_level_non_custom.append(dns)
            continue
        hosts_coll = dns.find("collectionProp[@name='DNSCacheManager.hosts']")
        if hosts_coll is None:
            if not is_custom:
                continue
            hosts_coll = ET.SubElement(dns, 'collectionProp', {'name': 'DNSCacheManager.hosts'})
        # Remove only entries for replaced hosts (or an existing stale entry for target domain).
        for entry in list(hosts_coll):
            name = _text(entry, 'StaticHost.Name').lower()
            if name in replaced_set or name == domain.lower():
                hosts_coll.remove(entry)
        if chosen_ip is not None and is_custom:
            entry = ET.SubElement(hosts_coll, 'elementProp', {'name': domain, 'elementType': 'StaticHost'})
            n_prop = ET.SubElement(entry, 'stringProp', {'name': 'StaticHost.Name'})
            n_prop.text = domain
            a_prop = ET.SubElement(entry, 'stringProp', {'name': 'StaticHost.Address'})
            a_prop.text = chosen_ip
            if dns in top_level_dns:
                has_top_level_pin = True

    if chosen_ip is not None and not has_top_level_pin:
        if has_scoped_enabled_dns:
            # Do not insert a plan-level manager over ThreadGroup-local managers (JMeter applies outer
            # managers last and replaces the resolver). Pin only ThreadGroups lacking an enabled custom manager.
            children = list(tree)
            for idx, child in enumerate(children):
                if child.tag.endswith('ThreadGroup') and idx + 1 < len(children) and children[idx + 1].tag == 'hashTree':
                    tg_tree = children[idx + 1]
                    tg_has_pin = any(
                        el.tag == 'DNSCacheManager'
                        and (el.get('enabled') or '').strip().lower() != 'false'
                        and _text(el, 'DNSCacheManager.isCustomResolver').lower() == 'true'
                        for el in list(tg_tree)
                    )
                    if not tg_has_pin:
                        holder = ET.Element('hashTree')
                        _add_dns_cache_manager(holder, domain, chosen_ip)
                        for offset, node in enumerate(list(holder)):
                            tg_tree.insert(offset, node)
        elif top_level_non_custom:
            # Promote the existing enabled top-level system manager to custom resolver so it honors the pin,
            # and clear any inactive saved custom DNS servers so unrelated hosts still fall back to OS DNS.
            dns = top_level_non_custom[0]
            custom_prop = dns.find("boolProp[@name='DNSCacheManager.isCustomResolver']")
            if custom_prop is None:
                custom_prop = ET.SubElement(dns, 'boolProp', {'name': 'DNSCacheManager.isCustomResolver'})
            custom_prop.text = 'true'
            servers_coll = dns.find("collectionProp[@name='DNSCacheManager.servers']")
            if servers_coll is not None:
                servers_coll.clear()
                servers_coll.set('name', 'DNSCacheManager.servers')
            hosts_coll = dns.find("collectionProp[@name='DNSCacheManager.hosts']")
            if hosts_coll is None:
                hosts_coll = ET.SubElement(dns, 'collectionProp', {'name': 'DNSCacheManager.hosts'})
            for entry in list(hosts_coll):
                name = _text(entry, 'StaticHost.Name').lower()
                if name in replaced_set or name == domain.lower():
                    hosts_coll.remove(entry)
            entry = ET.SubElement(hosts_coll, 'elementProp', {'name': domain, 'elementType': 'StaticHost'})
            n_prop = ET.SubElement(entry, 'stringProp', {'name': 'StaticHost.Name'})
            n_prop.text = domain
            a_prop = ET.SubElement(entry, 'stringProp', {'name': 'StaticHost.Address'})
            a_prop.text = chosen_ip
        else:
            holder = ET.Element('hashTree')
            _add_dns_cache_manager(holder, domain, chosen_ip)
            for offset, node in enumerate(list(holder)):
                tree.insert(offset, node)


def apply(content: bytes, environment: dict, other_base_urls: list[str]) -> tuple[bytes, dict]:
    """The run's copy of the plan under ``environment`` (with real secret values), and what changed."""
    secret = set(environment.get('secret_keys') or [])
    headers, variables = environment.get('headers') or {}, environment.get('variables') or {}
    raw_base_url = environment.get('base_url') or ''
    stripped_base_url = raw_base_url.strip()
    target = _origin(stripped_base_url)
    if (isinstance(raw_base_url, str) and raw_base_url != '' and not stripped_base_url) or (
        stripped_base_url and target is None
    ):
        raise ValueError(tr(
            f'环境地址「{raw_base_url}」不合法，已中止应用环境配置',
            f'Environment base_url "{raw_base_url}" is invalid; aborting environment application'))
    applied = {'base_url': environment.get('base_url') or '', 'hosts_replaced': [], 'note': None,
               'headers': sorted(headers), 'variables': sorted(variables), 'plan_headers_overridden': 0}
    if target is None and not headers and not variables and MARK.encode() not in content:
        return content, applied  # Nothing to apply: the plan runs byte for byte.
    try:
        root = ET.fromstring(content)
        tree = _top_tree(root)
    except (ET.ParseError, ValueError):
        # JMeter will say what is wrong with it; the environment cannot be placed in it.
        applied['note'] = tr('计划结构无法解析，环境的地址、请求头和变量都没有应用',
                             "The plan could not be parsed; the environment's address, headers and variables "
                             'were not applied')
        return content, applied
    _remove_marked(tree)
    if target is not None:
        known = [target]
        for other_url in other_base_urls:
            stripped_other = other_url.strip() if isinstance(other_url, str) else ''
            if not stripped_other:
                continue
            other_origin = _origin(stripped_other)
            if other_origin is None:
                raise ValueError(tr(
                    f'其他环境地址「{other_url}」不合法，已中止应用环境配置',
                    f'Alternate environment base_url "{other_url}" is invalid; aborting environment application'))
            known.append(other_origin)
        applied['hosts_replaced'], applied['note'] = _retarget_hosts(root, target, known)
        if applied['hosts_replaced']:
            _sync_pinned_dns_for_retargeted_plan(
                root, tree, target, stripped_base_url, applied['hosts_replaced']
            )
    if headers:
        applied['plan_headers_overridden'] = _override_plan_headers(root, {name.lower() for name in headers})
    elements = []
    for name, items in (('[环境] 请求头', {k: v for k, v in headers.items() if k not in secret}),
                        (f'{SECRET_MARK} 请求头', {k: v for k, v in headers.items() if k in secret})):
        if items:
            elements.append((0, _headers_element(name, items)))
    for name, items in (('[环境] 变量', {k: v for k, v in variables.items() if k not in secret}),
                        (f'{SECRET_MARK} 变量', {k: v for k, v in variables.items() if k in secret})):
        if items:
            elements.append((None, _variables_element(name, items)))  # Last: defined after the plan's own.
    for position, element in elements:
        index = 0 if position == 0 else len(tree)
        tree.insert(index, ET.Element('hashTree'))
        tree.insert(index, element)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True), applied


def scrub(path) -> bool:
    """Mask the secret values a finished run's copy of the plan carried. True when it changed the file."""
    try:
        with open(path, 'rb') as source:
            content = source.read()
    except OSError:
        return False
    if SECRET_MARK.encode() not in content:
        return False
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError(f'Failed to scrub secrets from malformed JMX snapshot: {exc}') from exc
    for element in root.iter():
        if (element.get('testname') or '').startswith(SECRET_MARK):
            for prop in element.iter('stringProp'):
                if prop.get('name') in ('Header.value', 'Argument.value'):
                    prop.text = SECRET_MASK
    with open(path, 'wb') as target:
        target.write(ET.tostring(root, encoding='utf-8', xml_declaration=True))
    return True
