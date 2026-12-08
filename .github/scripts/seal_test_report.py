#!/usr/bin/env python3
# Summarize the surefire XML reports of the build: total/passed/failed/skipped
# counts, then one line per skip reason naming the skipped tests.
#
# JUnit reports an assumption without a message only as "assumption is not
# true/false" and a message-less @Disabled only as "<method> is @Disabled", so for
# those the reason printed is the assume*(...) condition (or @Disabled) read from
# the test's source, walking up the test class hierarchy.
import collections
import glob
import os
import re
import xml.etree.ElementTree as ET

GENERIC = re.compile(r'^(Assumption failed: )?(assumption is not (true|false)|assumption was not met due to: ?)?$')
DISABLED_DEFAULT = re.compile(r'^(public |protected |private )?.* is @Disabled$')

_files = None


def source_index():
    global _files
    if _files is None:
        _files = {}
        for p in glob.glob('**/src/*/java/**/*.java', recursive=True):
            _files.setdefault(os.path.basename(p)[:-5], []).append(p)
    return _files


def find_source(fqcn):
    rel = fqcn.split('$')[0].replace('.', '/') + '.java'
    for p in source_index().get(os.path.basename(rel)[:-5], []):
        if p.replace(os.sep, '/').endswith(rel):
            return p
    return None


def balanced(text, start, open_ch, close_ch):
    depth = 0
    for i in range(start, len(text)):
        if text[i] == open_ch:
            depth += 1
        elif text[i] == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return text[start:]


def superclass(text, fqcn):
    simple = fqcn.split('$')[0].rsplit('.', 1)[-1]
    m = re.search(r'class\s+' + re.escape(simple) + r'\b[^{]*?\bextends\s+([\w.]+)', text)
    if not m:
        return None
    sup = m.group(1)
    if '.' in sup:
        return sup
    imp = re.search(r'import\s+([\w.]+\.' + re.escape(sup) + r')\s*;', text)
    if imp:
        return imp.group(1)
    return fqcn.rsplit('.', 1)[0] + '.' + sup


def assumptions_in(body):
    out = []
    for m in re.finditer(r'\b(assume\w*|Assumptions\.assume\w*)\s*\(', body):
        end = m.end() - 1
        call = m.group(1) + balanced(body, end, '(', ')')
        end += len(call) - len(m.group(1))
        # AssertJ assumeThat(x).isTrue(): keep the chained condition
        while True:
            c = re.match(r'\s*\.\s*(\w+)\s*\(', body[end:])
            if not c:
                break
            seg = balanced(body, end + c.end() - 1, '(', ')')
            call += '.' + c.group(1) + seg
            end += c.end() - 1 + len(seg)
        out.append(re.sub(r'\s+', ' ', call))
    return out


def hierarchy_texts(fqcn):
    texts = []
    cls = fqcn
    for _ in range(10):
        path = find_source(cls)
        if not path:
            break
        text = open(path, encoding='utf-8', errors='replace').read()
        texts.append(text)
        cls = superclass(text, cls)
        if not cls:
            break
    return texts


def method_bodies(texts, method, all_levels=False):
    """(is_disabled, body) of each definition of `method`, most-derived class first."""
    found = []
    for text in texts:
        for m in re.finditer(r'\b' + re.escape(method) + r'\s*\(', text):
            head = text[max(0, m.start() - 300):m.start()]
            if not re.search(r'\b(void|[\w<>\[\]]+)\s+$', head) or re.search(r'\b(new|return)\s+$', head):
                continue
            sig_end = balanced(text, m.end() - 1, '(', ')')
            after = text[m.end() - 1 + len(sig_end):]
            t = re.match(r'\s*(throws\s+[\w.,\s]+)?\{', after)
            if not t:
                continue
            disabled = bool(re.search(r'@Disabled\b[^;{}]*$', head))
            brace = m.end() - 1 + len(sig_end) + t.end() - 1
            found.append((disabled, balanced(text, brace, '{', '}')))
        if found and not all_levels:
            break
    return found


_cache = {}


def resolve(fqcn, method, generic_kind):
    key = (fqcn, method, generic_kind)
    if key in _cache:
        return _cache[key]
    texts = hierarchy_texts(fqcn)
    defs = method_bodies(texts, method)
    disabled = any(d for d, _ in defs)
    found = []
    where = 'test method'
    for _, body in defs:
        found += assumptions_in(body)
    if not found:
        # one or two levels of helpers the test method calls (e.g. newBuffer(...))
        seen = {method}
        frontier = [b for _, b in defs]
        for depth in range(2):
            nxt = []
            for body in frontier:
                for callee in re.findall(r'(?<![\w.])(\w+)\s*\(', body):
                    if callee in seen or callee in ('if', 'for', 'while', 'switch', 'catch', 'synchronized', 'return'):
                        continue
                    seen.add(callee)
                    for _, cb in method_bodies(texts, callee, all_levels=True):
                        a = assumptions_in(cb)
                        if a:
                            found += a
                            where = 'helper %s()' % callee
                        nxt.append(cb)
            if found:
                break
            frontier = nxt
    if not found:
        for text in texts:
            for m in re.finditer(r'@(BeforeEach|BeforeAll)\b[^{]*\{', text):
                found += assumptions_in(balanced(text, m.end() - 1, '{', '}'))
        where = '@BeforeEach/@BeforeAll'
    if found:
        uniq = list(collections.OrderedDict.fromkeys(found))[:3]
        reason = 'unmet assumption in %s: %s' % (where, '; '.join(uniq))
    elif disabled or generic_kind == 'disabled':
        reason = '@Disabled upstream in the test source (no reason text)'
    else:
        reason = 'unmet JUnit assumption (condition not located in the test sources)'
    _cache[key] = reason
    return reason


total = failures = errors = skipped = 0
reasons = collections.OrderedDict()
for path in sorted(glob.glob('**/target/surefire-reports/TEST-*.xml', recursive=True)):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        print('could not parse %s: %s' % (path, e))
        continue
    total += int(root.get('tests', 0))
    failures += int(root.get('failures', 0))
    errors += int(root.get('errors', 0))
    skipped += int(root.get('skipped', 0))
    for tc in root.iter('testcase'):
        s = tc.find('skipped')
        if s is None:
            continue
        fqcn = tc.get('classname', '')
        method = re.split(r'[({\[]', tc.get('name', ''))[0]
        msg = (s.get('message') or s.text or '').strip()
        msg = msg.splitlines()[0] if msg else ''
        if DISABLED_DEFAULT.match(msg):
            msg = resolve(fqcn, method, 'disabled')
        elif GENERIC.match(msg):
            msg = resolve(fqcn, method, 'assumption')
        msg = msg[:250]
        name = '%s#%s' % (fqcn.rsplit('.', 1)[-1], method)
        reasons.setdefault(msg, collections.OrderedDict())[name] = None

print('=' * 72)
if os.path.exists('build-leak.output'):
    out = open('build-leak.output', encoding='utf-8', errors='replace').read()
    m = re.search(r'All test cases passed\. (\d+) test cases ignored\.', out)
    if m:
        print('H2SPEC (testsuite-http2): all cases passed; the %s "failed" cases in its "N tests, ... failed" line are the '
              'cases upstream lists in testsuite-http2/pom.xml <excludeSpecs>, which h2spec-maven-plugin ignores'
              % m.group(1))
print('SEAL TEST SUMMARY: tests run=%d, passed=%d, failures=%d, errors=%d, skipped=%d'
      % (total, total - failures - errors - skipped, failures, errors, skipped))
print('SKIPPED TESTS BY REASON (%d distinct reasons):' % len(reasons))
budget = 14000
for msg, names in reasons.items():
    names = list(names)
    shown = ', '.join(names)
    if len(shown) > 300:
        cut = shown[:300].rsplit(', ', 1)[0]
        shown = '%s ...(+%d more)' % (cut, len(names) - cut.count(', ') - 1)
    line = 'SKIP [%d] reason="%s": %s' % (len(names), msg, shown)
    budget -= len(line)
    if budget < 0:
        print('... remaining skip reasons truncated')
        break
    print(line)
print('=' * 72)
