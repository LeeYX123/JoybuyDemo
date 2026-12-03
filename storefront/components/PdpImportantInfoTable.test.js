import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import PdpImportantInfoTable from './PdpImportantInfoTable.vue'

const TABLES = [
  {
    title: 'Important Information',
    header: ['Specification', 'Details'],
    rows: [
      { cells: ['Brand', 'ASUS'] },
      { cells: ['Model', 'H7607BA-SE033W'] },
      { cells: ['Long description that spans both columns.'], colspan: 2 },
    ],
  },
]

describe('PdpImportantInfoTable', () => {
  it('renders the real-site header and preserves row order', () => {
    const wrapper = mount(PdpImportantInfoTable, { props: { tables: TABLES } })
    expect(wrapper.findAll('thead th').map((cell) => cell.text())).toEqual([
      'Specification',
      'Details',
    ])
    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(3)
    expect(rows[0].findAll('td').map((cell) => cell.text())).toEqual(['Brand', 'ASUS'])
    expect(rows[1].findAll('td').map((cell) => cell.text())).toEqual([
      'Model',
      'H7607BA-SE033W',
    ])
  })

  it('renders a full-width row with colspan and never truncates text', () => {
    const wrapper = mount(PdpImportantInfoTable, { props: { tables: TABLES } })
    const long = wrapper.findAll('tbody tr')[2]
    const cells = long.findAll('td')
    expect(cells).toHaveLength(1)
    expect(cells[0].attributes('colspan')).toBe('2')
    expect(cells[0].text()).toBe('Long description that spans both columns.')
  })

  it('renders nothing when there are no tables', () => {
    const wrapper = mount(PdpImportantInfoTable, { props: { tables: [] } })
    expect(wrapper.find('table').exists()).toBe(false)
  })
})
