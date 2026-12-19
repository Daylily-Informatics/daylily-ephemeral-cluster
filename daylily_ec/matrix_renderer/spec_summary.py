"""Portable full-spec summaries alongside the selected two-slide comparison."""
import csv, html, json, re
from datetime import datetime

def scalar(raw):
    text=raw.strip()
    if re.fullmatch(r'(?:0\.\d+|1(?:\.0+)?)',text):return float(text),None
    match=re.fullmatch(r'(0\.\d+)[–-](0\.\d+)',text)
    if match:
        bounds=list(map(float,match.groups()));return bounds[0],bounds
    return None,None

def sv_triplets(raw):
    matches=list(re.finditer(r'(0\.\d+|1\.0+)\s*/\s*(0\.\d+|1\.0+)\s*/\s*(0\.\d+|1\.0+)',raw))
    return [{'precision':float(m[1]),'recall':float(m[2]),'f1':float(m[3]),'description':raw[m.end():matches[i+1].start() if i+1<len(matches) else len(raw)].strip()} for i,m in enumerate(matches)]

def reference(row):
    if row.get('reference_mode') in {'linear','pangenome'}:return row['reference_mode']
    if row['source_table']==2:return 'unverified'
    s=(row['label']+' '+row['synonym']).lower()
    if 'pangenome' in s:return 'pangenome'
    if 'linear' in s:return 'linear'
    return 'unverified'

def sv_scope(row,parts):
    if not parts:return 'unverified',False
    desc=parts[0]['description'].lower();label=row['label']
    if 'strict' in desc:return 'strict profile',False
    if 'native selected profile total; configured truth types del+ins' in desc:return 'NIST DEL+INS, TIDDIT',False
    if 'all eligible sv' in desc:return 'NIST, all SV types',False
    if label=='Bjuice v1.0':return 'NIST DEL+INS, historical',True
    if 'DRAGEN' in label:return 'NIST DEL+INS, native',True
    if label.startswith('ILMN + ONT linear'):return 'LongReadSV NIST*',True
    return 'see exact SV scope',False

def display(raw):
    return raw.replace('\n',' ').strip()

def missing_display(raw):
    """Keep scoped missing states distinct; none is a numeric zero."""
    value=raw.lower()
    if 'document-only proposal' in value:return 'Proposal; not run*'
    if 'identity/status unresolved' in value:return 'Identity/status unresolved'
    if 'no attempt' in value:return 'No attempt in inventory*'
    if 'incompatible' in value:return 'Incompatible profile'
    if 'hold' in value:return 'HOLD'
    if 'not applicable' in value or value.strip() in {'na','n/a'}:return 'N/A'
    if 'not configured' in value:return 'Not configured'
    if 'not assessed' in value:return 'Not assessed'
    if 'failed' in value:return 'Caller failed'
    if 'in flight' in value:return 'Historical in-flight*'
    if 'pending' in value:return 'Pending component*'
    return 'Unverified'

def write_spec_outputs(out,model,color_position,fill_for,text_color):
    rows=model.get('spec_rows',[]);external=model.get('commercial_rows',[])
    version=model.get('source_snapshot',{}).get('spec_version','draft')
    revision=model.get('source_snapshot',{}).get('drive_revision','unknown')
    modified=datetime.fromisoformat(model['source_snapshot']['document_modified_at'].replace('Z','+00:00')) if model.get('source_snapshot') else None
    if not rows:return {}
    resolved=[];long=[]
    fields=['source_table','source_row','label','synonym','dev_stage','reference_mode','snv_f1','small_indel_f1','sv_precision','sv_recall','sv_f1','sv_scope','sv_color_eligible','snv_full_precision','small_indel_full_precision','snv_TP','snv_FP','snv_FN','indel_TP','indel_FP','indel_FN','compute_usd_exact','task_window_hours_exact','basis','sv_metrics','cost_scope','wall','compute_usd','public_flag','configuration_id','analysis_unit_uid','primary_roi','execution_status','scientific_validation','combined_depth','original_sr_depth','ont_primary_depth','lifted_sr_depth','ont_mean_aligned_length','task_wall_seconds','observed_cpu_seconds','declared_task_thread_hours','native_task_cost_usd']
    for row in rows+external:
        parts=sv_triplets(row['sv_metrics']);scope,eligible=sv_scope(row,parts)
        r={**row,'reference_mode':reference(row),'sv_scope':scope,'sv_color_eligible':eligible}
        for key in ['precision','recall','f1']:r['sv_'+key]=parts[0][key] if parts else ''
        for mid,prefix in [('snv_f1','snv'),('small_indel_f1','indel')]:
            r['snv_full_precision' if prefix=='snv' else 'small_indel_full_precision']=row.get(mid+'_full_precision','')
            for key in ['TP','FP','FN']:r[prefix+'_'+key]=row.get(mid+'_counts',{}).get(key,'')
        resolved.append(r)
        for i,p in enumerate(parts,1):long.append({'source_table':row['source_table'],'source_row':row['source_row'],'product':row['label'],'callset_number':i,**p,'full_cell_context':row['sv_metrics']})
    with (out/'full_spec_summary.csv').open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore');w.writeheader();w.writerows(resolved)
    with (out/'sv_callsets_long.csv').open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=['source_table','source_row','product','callset_number','precision','recall','f1','description','full_cell_context']);w.writeheader();w.writerows(long)
    # An exact, narrow table for review, with full scope text kept in the CSV.
    md=['# Declared HG002 configuration snapshot',f"Baseline: [canonical Google Doc]({model['source_snapshot']['url']}). Pinned Drive revision {revision}, specification v{version}, modified {model['source_snapshot']['document_modified_at']}.",'',f'{len(rows)} product/configuration labels and {len(external)} external-service rows; global October 11–25 reconciliation in progress. Labels and aliases are not independent successful experiments. External assay equivalence remains unverified.',f"Supplement evidence cutoff: {model.get('matrix_ingestion',{}).get('cutoff','not supplied')}.",'','F1 displays use the source six-decimal values. Native pooled counts and full precision are retained where supplied. Costs and runtime windows retain their source scope. The public-view flag is descriptive metadata.','','| Row | Product/configuration | Ref. | SNV F1 | Small-indel F1 | SV F1 | SV scope | Compute USD | Wall / task window |','| --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    def clean(t):return str(t).replace('|','/').replace('\n',' ')
    for r in resolved:
        sv=f"{r['sv_f1']:.6f}" if r['sv_f1']!='' else display(r['sv_metrics'])
        md.append('| '+' | '.join(map(clean,[f"T{r['source_table']} R{r['source_row']}",r['label'],r['reference_mode'],r['snv_f1'],r['small_indel_f1'],sv,r['sv_scope'],r.get('compute_usd_exact',r['compute_usd']),r['wall']]))+' |')
    md+=['','SV scope: strict and all-SV-type results remain uncolored in the full matrix. The main SV color column includes native DRAGEN DEL+INS, historical Bjuice, and LongReadSV NIST hybrid measurements with their labels. * The six new hybrid rows say NIST profile without the complete profile identifier in Table 1; preserve that limitation. All secondary callsets remain separate in sv_callsets_long.csv.','','Research component success, workflow/report success, product export, preservation and clinical acceptance are separate gates. The source evidence basis and cost scope columns in full_spec_summary.csv retain these distinctions.']
    (out/'full_spec_summary.md').write_text('\n'.join(md)+'\n')
    # Long-form, vector matrix keeps the complete revision reviewable without
    # forcing every experimental condition onto the two-slide presentation.
    W=1900;rowh=34;top=208;H=top+rowh*len(resolved)+150
    svg=['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">'%(W,H,W,H),'<rect width="100%" height="100%" fill="white"/>']
    def txt(x,y,t,size=14,fill='#153747',bold=False,anchor='start'):
        return f'<text x="{x}" y="{y}" fill="{fill}" font-family="DejaVu Sans,Arial,sans-serif" font-size="{size}" font-weight="{700 if bold else 400}" text-anchor="{anchor}">{html.escape(str(t))}</text>'
    svg+=[txt(30,42,f'HG002 {len(resolved)}-row view — global reconciliation in progress',30,bold=True),txt(30,73,f'Baseline Drive revision {revision}, specification v{version}: {modified.strftime("%d %B %Y, %H:%M UTC")}. {len(rows)} configuration labels + {len(external)} external rows.'),txt(30,100,'SNV = SNPts+SNPtv counts. Small indel = INS_50+DEL_50 counts. Bjuice ranges color the lower F1 endpoint. Gray = unscored.'),txt(30,126,'SV profiles remain visible. Strict/all-SV-type results stay gray. LongReadSV NIST* hybrid rows require exact-profile review for matched comparisons.'),txt(30,152,'Costs are unscored because native tasks, retained-AU windows and selected CPU/QC scopes differ. Clinical vendor performance is unverified.')]
    columns=[(30,555,'Product / configuration'),(585,110,'Ref.'),(695,195,'SNV F1'),(890,195,'Small-indel F1'),(1085,150,'SV F1'),(1235,225,'SV scope'),(1460,180,'Task / wall window'),(1640,230,'Compute USD / scope')]
    for x,w,label in columns:
        svg.append(f'<rect x="{x}" y="{top-35}" width="{w}" height="35" fill="#133447"/>');svg.append(txt(x+6,top-12,label,14,'white',True))
    for i,r in enumerate(resolved):
        y=top+i*rowh;bg='#F1F5F6' if i%2==0 else '#FAFBFC'
        source_table=html.escape(str(r['source_table']),quote=True)
        source_row=html.escape(str(r['source_row']),quote=True)
        svg.append(f'<g data-source-table="{source_table}" data-source-row="{source_row}"><title>{html.escape(r["basis"]+" "+r["sv_metrics"]+" "+r["cost_scope"])}</title>')
        svg.append(f'<rect x="30" y="{y}" width="1840" height="{rowh}" fill="{bg}"/>')
        label=r['label']+(' [HOLD]' if r.get('scientific_hold') else '')
        svg.append(txt(36,y+22,label,13,bold=r['label'] in ['Bjuice v1.0','Bjuice v2.0','Altair v2.0 30× WGS']))
        svg.append(txt(591,y+22,r['reference_mode'],12))
        for x,w,mid,scaleid in [(695,195,'snv_f1','snp_f1'),(890,195,'small_indel_f1','indel_f1'),(1085,150,'sv_f1','sv_f1')]:
            value,bounds=scalar(r[mid]) if mid!='sv_f1' else (r[mid] if r[mid]!='' else None,None)
            raw=r[mid] if mid!='sv_f1' else (f'{value:.6f}' if value is not None else r['sv_metrics'])
            text=display(raw);fill='#E9EEF0';color='#526772';clipped=None
            if value is None:
                text=missing_display(raw)
            eligible=value is not None and (mid!='sv_f1' or r['sv_color_eligible'])
            if eligible:
                q,clipped=color_position(value,model['scales'][scaleid]);fill=fill_for(q);color=text_color(fill)
                if clipped:text+='^' if clipped=='above' else 'v'
            svg.append(f'<rect x="{x}" y="{y}" width="{w}" height="{rowh}" fill="{fill}" stroke="white"/>');svg.append(txt(x+w/2,y+22,text,12.5,color,eligible,'middle'))
        svg.append(txt(1241,y+22,r['sv_scope'],12))
        wall=r['wall'].split('\n')[0];cost=r.get('compute_usd_exact',r['compute_usd'].split('\n')[0])
        svg.append(txt(1466,y+22,wall,12))
        cost_text=str(cost)+(' native task estimate' if 'native task' in r['compute_usd'].lower() else ' estimate' if str(cost) not in ['NA',''] else '')
        svg.append(txt(1646,y+22,cost_text,10.5 if 'native task estimate' in cost_text else 12));svg.append('</g>')
    y=top+rowh*len(resolved)+34
    for i,(name,sid) in enumerate([('SNV','snp_f1'),('Small indel','indel_f1'),('SV','sv_f1')]):
        s=model['scales'][sid];x=30+i*615
        svg.append(txt(x,y,f"{name}: {s['min']*100:g}–{s['max']*100:g}% "+('linear' if sid=='sv_f1' else 'log remaining error'),13,bold=True))
        for j in range(65):svg.append(f'<rect x="{x+j*400/65}" y="{y+10}" width="{400/65+.1}" height="12" fill="{fill_for(j/64)}"/>')
        svg.append(txt(x,y+41,'0 less favorable',11));svg.append(txt(x+400,y+41,'1 more favorable',11,anchor='end'))
    svg.append(txt(30,H-42,f"Supplement evidence cutoff: {model.get('matrix_ingestion',{}).get('cutoff','not supplied')}. Generation time is recorded separately in the HTML and render receipt.",12))
    svg.append(txt(30,H-18,'* Dated owner-snapshot status, not global absence. HOLD: measured components do not establish scientific or product acceptance. See embedded provenance.',12));svg.append('</svg>')
    (out/'full_spec_heatmap.svg').write_text(''.join(svg))
    (out/'full_spec_resolved.json').write_text(json.dumps({'source_snapshot':model['source_snapshot'],'rows':resolved,'sv_callsets':long},indent=2,ensure_ascii=False)+'\n')
    return {'configuration_rows':len(rows),'external_service_rows':len(external),'sv_callset_rows':len(long)}
