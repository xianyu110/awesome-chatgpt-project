#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
README 链接检测工具（修复版）

修复点：
1. 仅使用 Python 标准库，不再依赖 requests（原脚本在本机 / 新环境直接 ImportError）。
2. URL 提取正则不再把尾随引号、中文逗号、中文右括号等并入 URL，消除大量假阳性。
3. 忽略代码块与行内代码中的示例 URL，避免把占位地址当成真实链接。
4. 对含中文等非 ASCII 字符的 URL 做 percent-encode，避免 UnicodeEncodeError。
5. 区分「硬失效（HTTP 4xx/5xx）」与「网络异常（超时 / DNS / TLS）」：
   - 只有 HTTP 4xx/5xx 计入 failed（写回 README 的失效数更可信）；
   - 网络异常单独列为 unreachable，提示人工复查，不再误伤有效站点。
6. JSON 保留原字段 total / success / failed / success_rate，兼容 auto-update.yml 的 jq 读取；
   新增 hard_failed / unreachable / checked_at 等字段。

用法：
    python3 check_links.py
    python3 check_links.py --file README.md --timeout 10 --workers 12
"""

import argparse
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

DEFAULT_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
    ),
    'Accept': 'text/html,application/xhtml+xml,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
}

# 只清理明确不可能属于 URL 结尾的标点；保留括号以便 URL 内含 () 时不截断
TRAILING_PUNCT = '.,;:!?\'"‘’“”.,;:!?，。；：！？、）》】』”’'
# 行内裸 URL 允许的字符（排除空白、引号、尖括号、方括号、中文标点）
BARE_URL_RE = re.compile(
    r'(?<![A-Za-z0-9_./:-])(https?://[^\s<>"\'`\[\]（）【】《》，。；：！？、]+)',
    re.IGNORECASE,
)
MD_LINK_RE = re.compile(r'!?\[([^\]]*)\]\(', re.IGNORECASE)


def strip_code_blocks(content: str) -> str:
    """用等长空白替换代码块与行内代码，保持原始偏移量不变。"""
    out = list(content)
    patterns = [r'```[\s\S]*?```', r'~~~[\s\S]*?~~~', r'`[^`\n]+`']
    for pat in patterns:
        for m in re.finditer(pat, content):
            for i in range(m.start(), m.end()):
                if out[i] != '\n':
                    out[i] = ' '
    return ''.join(out)


def clean_url(url: str, trim_parens: bool = False) -> str:
    url = url.strip().rstrip(TRAILING_PUNCT)
    if trim_parens:
        # 裸 URL 若被 (...) 包裹或尾随多余右括号，逐个去掉不平衡的 ')'
        while url.endswith(')') and url.count(')') > url.count('('):
            url = url[:-1].rstrip(TRAILING_PUNCT)
    # 去掉 HTML 实体残留 &amp; 造成的伪参数
    url = url.replace('&amp;', '&')
    return url


def mask_md_links(content: str) -> str:
    """把已提取的 Markdown 链接整体替换为等长空格，避免裸 URL 扫描重复命中。"""
    out = list(content)
    for m in MD_LINK_RE.finditer(content):
        i = m.end()
        depth = 1
        while i < len(content) and depth > 0:
            if content[i] == '(':
                depth += 1
            elif content[i] == ')':
                depth -= 1
            i += 1
        for k in range(m.start(), min(i, len(content))):
            if out[k] != '\n':
                out[k] = ' '
    return ''.join(out)


def encode_url(url: str) -> str:
    """对路径/查询中的非 ASCII 字符做 percent-encode，避免 urllib 报错。"""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    query = urllib.parse.quote(parts.query, safe="=&?/:@!$'()*+,;~-._%#")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def extract_links_from_markdown(file_path: str) -> dict:
    """提取 Markdown 中的唯一 URL -> 链接文本（自动去尾随标点、忽略代码）。"""
    with open(file_path, 'r', encoding='utf-8') as f:
        raw = f.read()
    content = strip_code_blocks(raw)
    found = {}

    # 1) Markdown 链接 [text](url)：用括号配对支持 URL 中含 ()
    for m in MD_LINK_RE.finditer(content):
        i = m.end()
        depth = 1
        start = i
        while i < len(content) and depth > 0:
            if content[i] == '(':
                depth += 1
            elif content[i] == ')':
                depth -= 1
            i += 1
        url = clean_url(content[start:i - 1])
        if url.lower().startswith(('http://', 'https://')):
            found.setdefault(url, m.group(1).strip()[:80] or url[:80])

    # 2) 裸 URL（屏蔽已解析的 Markdown 链接）
    bare_content = mask_md_links(content)
    for m in BARE_URL_RE.finditer(bare_content):
        url = clean_url(m.group(0), trim_parens=True)
        if url and url.lower().startswith(('http://', 'https://')) and url not in found:
            found[url] = url[:80]

    return found


def check_url(url: str, timeout: int, insecure: bool) -> dict:
    """HEAD 优先，遇异常改用 GET 兜底；区分 HTTP 错误与网络异常。"""
    target = encode_url(url)
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    last_err = None
    for method in ('HEAD', 'GET'):
        req = urllib.request.Request(target, headers=DEFAULT_HEADERS, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return {
                    'status': 'success',
                    'status_code': resp.status,
                    'message': 'OK',
                    'method': method,
                }
        except urllib.error.HTTPError as e:
            # HEAD 被拒（405/403/501）时用 GET 再试一次
            if method == 'HEAD' and e.code in (403, 405, 501):
                last_err = e
                continue
            return {
                'status': 'failed',
                'status_code': e.code,
                'message': f'HTTP {e.code}',
                'method': method,
            }
        except Exception as e:
            last_err = e
            # HEAD 网络失败时仍给 GET 一次机会
            continue

    err_name = type(last_err).__name__ if last_err else 'UnknownError'
    detail = str(last_err)[:100] if last_err else ''
    return {
        'status': 'unreachable',
        'status_code': None,
        'message': f'{err_name}: {detail}' if detail else err_name,
        'method': 'HEAD/GET',
    }


def check_links(links: dict, timeout: int, workers: int, insecure: bool) -> list:
    results = []
    total = len(links)
    print(f'开始检测 {total} 个唯一链接（超时 {timeout}s，并发 {workers}）...\n', flush=True)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(check_url, url, timeout, insecure): (url, text)
            for url, text in links.items()
        }
        for n, future in enumerate(as_completed(futures), 1):
            url, text = futures[future]
            try:
                item = future.result()
            except Exception as e:
                item = {
                    'status': 'unreachable',
                    'status_code': None,
                    'message': f'CheckError: {e}',
                    'method': '-',
                }
            item['url'] = url
            item['text'] = text
            results.append(item)
            icon = {'success': '✓', 'failed': '✗', 'unreachable': '?'}[item['status']]
            print(f'[{n}/{total}] {icon} {item["message"]:<28} {url[:90]}', flush=True)
    results.sort(key=lambda x: x['url'])
    return results


def md_table(rows: list, code_col: bool = False) -> str:
    lines = ['| 序号 | 链接文本 | URL | 状态 |', '|------|---------|-----|------|']
    for idx, r in enumerate(rows, 1):
        text = str(r['text']).replace('|', '\\|')[:80]
        url = r['url'].replace('|', '%7C')
        url_cell = f'`{url}`' if code_col else url
        lines.append(f'| {idx} | {text} | {url_cell} | {r["message"]} |')
    return '\n'.join(lines)


def generate_report(results: list, output_file: str) -> dict:
    ok = [r for r in results if r['status'] == 'success']
    failed = [r for r in results if r['status'] == 'failed']
    unreachable = [r for r in results if r['status'] == 'unreachable']
    total = len(results)
    rate = (len(ok) / total * 100) if total else 0.0

    now = datetime.now()
    report = [
        '# 链接检测报告',
        '',
        f'**检测时间**: {now.strftime("%Y-%m-%d %H:%M:%S")}',
        '',
        '## 📊 统计信息',
        '',
        f'- 总链接数（去重）: {total}',
        f'- ✅ 有效链接: {len(ok)}',
        f'- ❌ 硬失效（HTTP 4xx/5xx）: {len(failed)}',
        f'- ⚠️ 网络异常（超时/DNS/TLS，需复查）: {len(unreachable)}',
        f'- 成功率: {rate:.2f}%',
        '',
        '> 说明：仅 HTTP 4xx/5xx 计入硬失效；网络异常可能由本机或目标站临时波动导致，请人工复核后再决定是否删除。',
        '',
        '---',
        '',
        '## ❌ 硬失效链接列表',
        '',
    ]

    if failed:
        report.append(md_table(failed, code_col=True))
    else:
        report.append('🎉 未发现 HTTP 4xx/5xx 硬失效链接。')

    report += ['', '---', '', '## ⚠️ 网络异常 / 需人工复查', '']
    if unreachable:
        report.append(md_table(unreachable, code_col=True))
    else:
        report.append('无')

    report += ['', '---', '', '## ✅ 有效链接列表', '']
    if ok:
        report += [
            f'共 {len(ok)} 个有效链接',
            '',
            '<details>',
            '<summary>点击展开查看</summary>',
            '',
            md_table(ok),
            '',
            '</details>',
        ]
    else:
        report.append('无')

    with open(output_file, 'w', encoding='utf-8') as f:
        f.write('\n'.join(report) + '\n')

    json_file = output_file.replace('.md', '.json')
    summary = {
        'check_time': now.isoformat(),
        'total': total,
        'success': len(ok),
        'failed': len(failed),          # 硬失效，兼容原 auto-update.yml
        'hard_failed': len(failed),
        'unreachable': len(unreachable),
        'success_rate': round(rate, 2),
        'results': results,
    }
    with open(json_file, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(
        f'\n✅ 报告已生成: {output_file}\n'
        f'   有效 {len(ok)} | 硬失效 {len(failed)} | 网络异常 {len(unreachable)} | 成功率 {rate:.2f}%'
    )
    return summary


def main():
    parser = argparse.ArgumentParser(description='检测 Markdown 文件中的链接有效性')
    parser.add_argument('--file', default='README.md', help='待检测的 Markdown 文件（默认 README.md）')
    parser.add_argument('--timeout', type=int, default=10, help='单次请求超时秒数（默认 10）')
    parser.add_argument('--workers', type=int, default=12, help='并发线程数（默认 12）')
    parser.add_argument('--output', default='link_check_report.md', help='报告输出路径')
    parser.add_argument('--insecure', action='store_true', help='跳过 TLS 证书校验（仅排障时使用）')
    args = parser.parse_args()

    print('=' * 60)
    print('README.md 链接检测工具（修复版）')
    print('=' * 60)
    print('\n📝 正在提取链接...')
    links = extract_links_from_markdown(args.file)
    print(f'✅ 提取到 {len(links)} 个唯一链接\n')
    results = check_links(links, args.timeout, args.workers, args.insecure)
    print('\n' + '=' * 60)
    print('📊 生成检测报告...')
    summary = generate_report(results, args.output)
    if summary['hard_failed'] > 0:
        print('\n❌ 存在硬失效链接，请查看报告中的「硬失效链接列表」。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
