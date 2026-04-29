import os

template_dir = r"c:\Users\Arfath.khan\Downloads\hrms_redesign\hrms\templates"

keep_files = [
    "employee\\my_info.html", 
    "supervisor\\my_info.html",
    "itadmin\\employees.html",
    "hr\\it_landing.html"
]

for root, dirs, files in os.walk(template_dir):
    for f in files:
        if f.endswith('.html'):
            filepath = os.path.join(root, f)
            rel_path = os.path.relpath(filepath, template_dir)
            
            should_skip = False
            for kf in keep_files:
                if kf in rel_path:
                    should_skip = True
                    break
            
            if should_skip:
                continue
                
            with open(filepath, 'r', encoding='utf-8') as file:
                content = file.read()
                
            if '<div class="stat-row">' not in content:
                continue
                
            lines = content.split('\n')
            final_lines = []
            in_stat_row = False
            div_depth = 0
            
            for line in lines:
                if '<div class="stat-row">' in line:
                    in_stat_row = True
                    div_depth = line.count('<div') - line.count('</div')
                    continue
                
                if in_stat_row:
                    div_depth += line.count('<div') - line.count('</div')
                    if div_depth <= 0:
                        in_stat_row = False
                    continue
                
                final_lines.append(line)
                
            with open(filepath, 'w', encoding='utf-8') as file:
                file.write('\n'.join(final_lines))
            print(f'Removed stat-row from {rel_path}')
