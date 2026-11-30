"""Строит проверенную базу решений ПА из локальных условий 8–9 класса."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data" / "attestation-conditions-8-9.json"
TARGET = ROOT / "src" / "mipt_auto" / "resources" / "attestation-solutions-8-9.json"

# Тело solve(lines) для каждого типа задания. Все форматы ввода и вывода
# обрабатываются общей частью ниже и проверяются по примерам из условий.
SOLVERS = {
    "533ef801": "a, b = map(int, lines[0].split()); return f'{a}\\n{a+b}'",
    "55d23a15": "return 'Проект: ' + lines[0]",
    "6603b38c": "return lines[0]",
    "7516b45b": "a, b = lines[0].split(); return a.lower() + '_' + b.lower()",
    "8b1423cc": "return lines[0] + ': ' + lines[1]",
    "ad205489": "a, b = map(int, lines[0].split()); return f'{a} + {b} = {a+b}'",
    "b3550ddf": "return 'C:\\\\data\\\\' + lines[0]",
    "c57cdd8e": "return 'python ' + lines[0]",
    "ef513b51": "return lines[0] + '@school.example'",
    "fba6d337": "a, b = lines[0].split('@'); return a[0] + '***@' + b",
    "1c682d4d": "n = int(lines[0]); return f'{n//60} {n%60}'",
    "22faa53f": "a, b = map(float, lines[0].split()); return f'{(a+b)/2:.1f}'",
    "312f0a79": "n, k = map(int, lines[0].split()); return str((n+k-1)//k)",
    "34b7f91e": "n = int(lines[0]); return f'{n//100} руб. {n%100} коп.'",
    "3d138cab": "return str(int(lines[0]) != 0)",
    "4e4238cf": "a, b = map(int, lines[0].split()); return f'Итого: {a*b} руб.'",
    "5c549663": "a, b, c = lines[0].split(); return f'{a} {b[0]}.{c[0]}.'",
    "808313a2": "a, b = map(int, lines[0].split()); return str(a*b)",
    "85e1e659": "a, b = map(int, lines[0].split()); return str(a*b)",
    "a866f18c": "a, b = map(int, lines[0].split()); return str(a+b)",
    "107c7efc": "return str(int(lines[0], 2))",
    "11a9ca9b": "a = int(lines[0]); return str(0 if a < 7 else 100 if a < 18 else 250)",
    "14f7baa7": "a, b = map(int, lines[0].split()); return 'division by zero' if b == 0 else str(a//b)",
    "39a08e0c": "a, b, x = map(int, lines[0].split()); return 'YES' if a <= x <= b else 'NO'",
    "94a43e7c": "a, b, c, d = map(int, lines[0].split()); return 'YES' if max(a,c) <= min(b,d) else 'NO'",
    "9cdc3787": "a = int(lines[0]); return 'low' if a < 50 else 'middle' if a < 80 else 'high'",
    "be6287b1": "a, b, c, d = map(int, lines[0].split()); return str(max(0, min(b,d)-max(a,c)))",
    "bf7348ab": "a,b,c,d,x = map(int, lines[0].split()); return 'YES' if a <= x <= b or c <= x <= d else 'NO'",
    "ecf2acd4": "a,b = lines[0].split(); return 'draw' if a == b else 'first' if (a,b) in {('камень','ножницы'),('ножницы','бумага'),('бумага','камень')} else 'second'",
    "2f9e5e65": "return ''.join(c.lower() for c in lines[0] if c.isalpha())",
    "4c9c22e4": "return str(max(map(int, lines[1].split())))",
    "65fd74fc": "a,b = lines; v=[str(i) for i,c in enumerate(a,1) if c == b]; return ' '.join(v) if v else '0'",
    "91c61b39": "s=lines[0]; return str(sum(c.isdigit() and (i == 0 or not s[i-1].isdigit()) for i,c in enumerate(s)))",
    "96cc4c6a": "v=[x for x in map(int,lines[1].split()) if x>0]; return str(min(v) if v else -1)",
    "aea59a62": "v=list(map(int,lines[1].split())); return str(sum(v[1::2]))",
    "d299991f": "l,r,d=map(int,lines[0].split()); return str(r//d-(l-1)//d)",
    "dd2e9b35": "return str(sum(c in 'aeiouAEIOU' for c in lines[0]))",
    "3a993898": "return ' '.join(str(max(0,int(x))) for x in lines[1].split())",
    "4119fbfc": "v=list(map(int,lines[1].split())); return str(max((i for i,x in enumerate(v,1) if x>0),default=0))",
    "68791b3d": "v=list(map(int,lines[1].split())); t=int(lines[2]); return str(sum(v[i]+v[j]==t for i in range(len(v)) for j in range(i+1,len(v))))",
    "8dcb95be": "v=list(map(int,lines[0].split())); return str(sum(v[:v.index(0)]))",
    "9081b926": "return ' '.join(lines[0].split())",
    "bbde4c9f": "v=list(map(int,lines[1].split())); return str(max((i for i,x in enumerate(v,1) if x%2==0),default=0))",
    "da1ae063": "v=[x for x in map(int,lines[1].split()) if 0<=x<=100]; return f'{sum(v)/len(v):.1f}' if v else 'empty'",
    "124b472d": "v=list(map(int,lines[1].split())) if len(lines)>1 else []; return f'{sum(v)/len(v):.1f}' if v else 'empty'",
    "39236c8f": "return lines[0][0] if lines[0] else 'empty'",
    "3db12b35": "l,r=map(int,lines[0].split()); return str((l+r)*(r-l+1)//2)",
    "54ebbe19": "a,b=lines[0].split(); return 'allow' if int(a)>=14 and b=='yes' else 'deny'",
    "5a082cfa": "a,b=map(int,lines[0].split()); return str(a+b)",
    "8a5bb652": "s=lines[0]; return s[0]+'*'*(len(s)-1) if s else 'empty'",
    "9aa65817": "s=lines[0]; k,sep,v=s.partition('='); return k+'=***' if k in {'token','password'} else s",
    "a78ad4b8": "a,b,c,d=map(int,lines[0].split()); return 'touch' if max(a,c)==min(b,d) else 'no'",
    "fb9e3063": "return str(max(map(int,lines[1].split())))",
    "000c8a6f": "return lines[0]",
    "3beca40f": "a,b=lines[0].split('@'); return a[0]+'***@'+b",
    "3ff65e0a": "return 'Проект: '+lines[0]",
    "62d584c4": "return '\\n'.join(f'{i}. {line}' for i,line in enumerate(lines,1))",
    "8affb386": "a,b=lines[0].split(); return a+'/'+b",
    "9cf648fa": "a,b=lines[0].split(); return a.lower()+'_'+b.lower()",
    "b677199c": "return 'C:\\\\data\\\\'+lines[0]",
    "d586bf51": "return lines[0]+'@school.example'",
    "eabd0b73": "a,b=map(int,lines[0].split()); return f'{a} + {b} = {a+b}'",
    "191e31c5": "a,b=map(int,lines[0].split()); return str(a*b)",
    "28855837": "a,b,c=lines[0].split(); return f'{a} {b[0]}.{c[0]}.'",
    "4a4b88fe": "a,b=map(int,lines[0].split()); return str(a*b)",
    "4eacd7ec": "n,k=map(int,lines[0].split()); return str((n+k-1)//k)",
    "7675cfe6": "v=list(map(int,lines[0].split())); return str(round(sum(v)/3))",
    "81e23b7d": "return str(int(lines[0]) != 0)",
    "8a233032": "n=int(lines[0]); return f'{n//60} {n%60}'",
    "e86d0c41": "return str(abs(int(lines[0]))%10)",
}


def make_code(condition: str, solver: str) -> str:
    before, output = condition.split("Выходные данные", 1)
    output = output.split("Пример 1", 1)[0].strip()
    paired = "В первой строке дано количество пар" in before
    checking = "Сразу после каждого набора идёт предложенный ответ" in before
    named = "Каждый набор начинается с имени" in before
    selected = "q — количество наборов" in before and "s — номер выбранного набора" in before
    body = "\n".join("    " + line for line in solver.split("\n"))
    code = "import sys\n\ndef solve(lines):\n" + body + "\n\n"
    code += "data = iter(sys.stdin.read().splitlines())\nhead = list(map(int, next(data).split()))\nq = head[0]\n"
    code += "s = head[1] if len(head) > 1 else None\n"
    code += f"items = []\nfor i in range({ '2*q' if paired else 'q' }):\n"
    code += "    name = next(data) if " + str(named) + " else None\n"
    code += "    k = int(next(data))\n    lines = [next(data) for _ in range(k)]\n"
    code += "    result = solve(lines)\n"
    if checking:
        code += "    r = int(next(data))\n    proposed = '\\n'.join(next(data) for _ in range(r))\n"
        code += "    items.append((name, 'YES' if proposed == result else 'NO'))\n"
    else:
        code += "    items.append((name, result))\n"
    code += "out = []\n"
    if selected:
        code += "out.append(items[s-1][1])\n"
    elif paired:
        code += "for i in range(q):\n    out.append(f'CASE {i+1} ' + ('SAME' if items[2*i][1] == items[2*i+1][1] else 'DIFFERENT'))\n"
    elif checking:
        code += "for i, (_, result) in enumerate(items, 1):\n    out.append(f'CASE {i} {result}')\n"
    elif output.startswith("Упорядочьте наборы по именам"):
        code += "for name, result in sorted(items):\n    out.append(name)\n    out.append(result)\n"
    elif "Перед каждой строкой результата" in output:
        code += "for name, result in items:\n    out.extend(name + ': ' + line for line in result.split('\\n'))\n"
    elif output.startswith("Начните с последнего набора"):
        code += "for i in range(len(items)-1, -1, -1):\n    out.append(f'CASE {i+1}')\n    out.append(items[i][1])\n"
    elif "строку RUN i" in output:
        code += "for i, (_, result) in enumerate(items, 1):\n    out.append(f'RUN {i}')\n    out.append(result)\n"
    elif "LINES число_строк" in output:
        code += "for i, (_, result) in enumerate(items, 1):\n    out.append(f'CASE {i}')\n    out.append(result)\n    out.append(f'LINES {len(result.split(chr(10)))}')\n    out.append(f'CHARS {len(result)}')\n"
    elif "каждую строку результата с её номером" in output:
        code += "for i, (_, result) in enumerate(items, 1):\n    out.append(f'CASE {i}')\n    out.extend(f'{j}: {line}' for j, line in enumerate(result.split('\\n'), 1))\n"
    else:
        code += "for i, (_, result) in enumerate(items, 1):\n    out.append(f'CASE {i}')\n    out.append(result)\n"
    return code + "sys.stdout.write('\\n'.join(out))\n"


def main():
    records = json.loads(SOURCE.read_text(encoding="utf-8"))["records"]
    if len(records) != 70 or set(SOLVERS) != {r["fingerprint"][:8] for r in records}:
        raise RuntimeError("Список из 70 проверенных условий изменился; проверьте соответствия")
    solutions = [{"task_number": r["task_number"], "fingerprint": r["fingerprint"],
                  "condition": r["condition"], "code": make_code(r["condition"], SOLVERS[r["fingerprint"][:8]])}
                 for r in sorted(records, key=lambda r: (r["task_number"], r["fingerprint"]))]
    TARGET.write_text(json.dumps({"schema_version": 1, "course_key": "python-8-9",
                                  "solutions": solutions}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(TARGET)


if __name__ == "__main__":
    main()
