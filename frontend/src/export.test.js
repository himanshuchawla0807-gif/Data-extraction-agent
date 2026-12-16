import { describe, expect, it } from 'vitest';
import { buildExportRows, restoreCell } from './utils';

describe('spreadsheet export', () => {
  it('retains zero, false and structured extraction values and omits action columns', () => {
    const rows = buildExportRows([{ a: 0, b: false, c: { value: '**Revenue** ||CITE:source||' }, analysis: 'Verified' }],
      [{ accessor: 'a', label: 'Amount' }, { accessor: 'b', label: 'Present' }, { accessor: 'c', label: 'Name' }, { label: '+' }], true);
    expect(rows).toEqual([['Amount', 'Present', 'Name', 'Analysis'], [0, false, 'Revenue', 'Verified']]);
  });
});

describe('saved extraction results', () => {
  it.each([0, false])('retains %s and its source metadata when restoring a cell', value => {
    const cell = { value, citations: ['p1'], reasoning: 'Verified', badge: 'ok' };
    expect(restoreCell(cell)).toEqual(cell);
    expect(restoreCell(value)).toBe(value);
    expect(restoreCell(null)).toBe('');
  });
});

describe('analysis and literal field values', () => {
  const fields = [{ accessor: 'a', label: 'Amount' }, { accessor: 'b', label: 'Active' }];
  it('collects cell reasoning in field order only on request', () => {
    const data = [{
      b: { value: false, reasoning: 'Not renewed' },
      a: { value: 0, reasoning: '**No fees** ||CITE:doc||' },
    }];
    expect(buildExportRows(data, fields, true)[1]).toEqual([0, false, 'Amount: No fees\nActive: Not renewed']);
    expect(buildExportRows(data, fields)[1]).toEqual([0, false]);
  });

  it('keeps a legacy row summary and handles blank summaries', () => {
    const a = { value: 1, reasoning: 'Detail' };
    const rows = buildExportRows([{ a, analysis: 'Summary' }, { a, reasoning: '  ' }], fields, true);
    expect(rows.map(row => row[2])).toEqual(['Analysis', 'Summary', 'Amount: Detail']);
  });

  it('keeps plus-prefixed fields, reference numbers and machine identifiers intact', () => {
    const columns = [
      { label: '+ Change', accessor: 'delta' },
      { label: 'Invoice', accessor: 'invoice' },
      { label: 'SKU', accessor: 'sku' },
      { label: '+', accessor: 'action', id: 999999 },
    ];
    const data = [{ delta: 0, invoice: '#00123', sku: 'EU_2026_Q4 ||CITE:p1||' }];
    expect(buildExportRows(data, columns)).toEqual([
      ['+ Change', 'Invoice', 'SKU'], [0, '#00123', 'EU_2026_Q4'],
    ]);
  });

  it('removes actual Markdown formatting around labels without merging lines', () => {
    const data = [{ a: '## Total\n_Annual_ **amount**', b: 'FY_2026\nQ1_USD' }];
    expect(buildExportRows(data, fields)[1]).toEqual(['Total\nAnnual amount', 'FY_2026\nQ1_USD']);
  });
});
