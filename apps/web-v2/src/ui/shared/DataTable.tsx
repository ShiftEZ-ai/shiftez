import { flexRender, getCoreRowModel, getSortedRowModel, useReactTable, type ColumnDef, type RowSelectionState, type SortingState, type VisibilityState } from '@tanstack/react-table'
import { useState } from 'react'
import { Checkbox } from '../primitives/Checkbox'

type DataTableProps<T> = { data: T[]; columns: ColumnDef<T>[]; getRowId?: (row: T) => string }
export function DataTable<T>({ data, columns, getRowId }: DataTableProps<T>) {
  const [rowSelection, setRowSelection] = useState<RowSelectionState>({})
  const [sorting, setSorting] = useState<SortingState>([])
  const [columnVisibility, setColumnVisibility] = useState<VisibilityState>({})
  const table = useReactTable({ data, columns, state: { rowSelection, sorting, columnVisibility }, enableRowSelection: true, onRowSelectionChange: setRowSelection, onSortingChange: setSorting, onColumnVisibilityChange: setColumnVisibility, getCoreRowModel: getCoreRowModel(), getSortedRowModel: getSortedRowModel(), getRowId })
  return <section aria-label="Data table" className="space-y-2">
    <div className="flex flex-wrap items-center gap-2" aria-label="Column visibility">
      {table.getAllLeafColumns().map(column => <label key={column.id} className="v2-check"><input type="checkbox" checked={column.getIsVisible()} onChange={column.getToggleVisibilityHandler()} /><span>{typeof column.columnDef.header === 'string' ? column.columnDef.header : column.id}</span></label>)}
    </div>
    <div className="overflow-auto rounded-panel border border-line"><table className="w-full border-collapse text-left text-sm"><thead className="bg-subtle"><tr><th scope="col" className="border-b border-line px-3 py-3"><Checkbox aria-label="Select all rows" checked={table.getIsAllRowsSelected()} aria-checked={table.getIsSomeRowsSelected() ? 'mixed' : table.getIsAllRowsSelected()} onCheckedChange={value => table.toggleAllRowsSelected(Boolean(value))} /></th>{table.getHeaderGroups()[0].headers.map(header => <th scope="col" key={header.id} className="border-b border-line px-3 py-3 font-medium">{header.isPlaceholder ? null : <button type="button" className="min-h-11 text-left" onClick={header.column.getToggleSortingHandler()}>{flexRender(header.column.columnDef.header, header.getContext())}{header.column.getIsSorted() === 'asc' ? ' ↑' : header.column.getIsSorted() === 'desc' ? ' ↓' : ''}</button>}</th>)}</tr></thead><tbody>{table.getRowModel().rows.map((row, index) => <tr key={row.id} tabIndex={0} className="focus-within:bg-accent-soft hover:bg-subtle" onKeyDown={event => { if (event.key === 'ArrowDown') { event.preventDefault(); (event.currentTarget.nextElementSibling as HTMLElement | null)?.focus() } if (event.key === 'ArrowUp') { event.preventDefault(); (event.currentTarget.previousElementSibling as HTMLElement | null)?.focus() } }}><td className="border-b border-line px-3 py-3"><Checkbox aria-label={`Select row ${index + 1}`} checked={row.getIsSelected()} onCheckedChange={value => row.toggleSelected(Boolean(value))} /></td>{row.getVisibleCells().map(cell => <td key={cell.id} className="border-b border-line px-3 py-3">{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>)}</tr>)}</tbody></table></div>
  </section>
}
