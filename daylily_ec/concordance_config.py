"""Explicit HG002 configuration emitted by maintained fixture generators.

The pinned DayOA clone owns the shared SNV/SV region definitions. DYEC does not
copy coordinates, inspect reference contents, or guess an alternative asset.
"""
from copy import deepcopy

HG002_SNV_SOURCE = {'mode':'explicit', 'definitions_file':'workflow/resources/concordance/hg002_smvar_v5q_v1.json'}
HG002_SOURCE = {'mode':'explicit', 'definitions_file':'workflow/resources/concordance/hg002_regions_v1.json'}
HG002_SV_TRUTH = {
    'release':'v5.0q', 'sample':'HG002', 'reference_build':'GRCh38',
    'vcf':'/fsx/references/genomic_data/organism_annotations/H_sapiens/hg38/controls/giab/sv/v5.0q/HG002/giabHCv5q/HG002_GRCh38_v5.0q_stvar.vcf.gz',
    'tbi':'/fsx/references/genomic_data/organism_annotations/H_sapiens/hg38/controls/giab/sv/v5.0q/HG002/giabHCv5q/HG002_GRCh38_v5.0q_stvar.vcf.gz.tbi',
    'benchmark_bed':'/fsx/references/genomic_data/organism_annotations/H_sapiens/hg38/controls/giab/sv/v5.0q/HG002/giabHCv5q/HG002_GRCh38_v5.0q_stvar.benchmark.bed',
}


def hg002_concordance(*, sample_ids, sv_enabled):
    selected = {'schema':'dayoa.concordance/1','frozen_bindings':'config/concordance/resolved.json','samples':{}}
    if 'HG002' in sample_ids:
        selected['samples']['HG002'] = {
            'snv':{'enabled':True,'source':deepcopy(HG002_SNV_SOURCE)},
            'sv':{'enabled':bool(sv_enabled),'source':deepcopy(HG002_SOURCE),'truth':deepcopy(HG002_SV_TRUTH)}}
    return selected
