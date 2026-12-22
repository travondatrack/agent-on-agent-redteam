import { Bar, BarChart, CartesianGrid, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

export type BarDatum = {
  name: string
  value: number
  color?: string
}

export function HorizontalDistributionChart({
  data,
  height = 220,
}: {
  data: BarDatum[]
  height?: number
}) {
  return (
    <div className="chart" style={{ height }} aria-hidden="true">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} layout="vertical" margin={{ left: 10, right: 20, top: 8, bottom: 4 }}>
          <CartesianGrid stroke="var(--line)" horizontal={false} />
          <XAxis
            type="number"
            allowDecimals={false}
            tick={{ fill: 'var(--subtle)', fontSize: 12 }}
            tickLine={false}
            axisLine={false}
          />
          <YAxis
            type="category"
            dataKey="name"
            width={126}
            tick={{ fill: 'var(--subtle)', fontSize: 12 }}
            tickLine={false}
            axisLine={false}
          />
          <Tooltip
            cursor={{ fill: 'var(--hover)' }}
            contentStyle={{ background: 'var(--panel)', borderColor: 'var(--line)' }}
          />
          <Bar dataKey="value" radius={[0, 4, 4, 0]} maxBarSize={22} isAnimationActive={false}>
            {data.map((entry, idx) => (
              <Cell key={entry.name + idx} fill={entry.color || 'var(--chart-a)'} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

export function TokenBreakdownChart({
  data,
  height = 200,
}: {
  data: BarDatum[]
  height?: number
}) {
  return (
    <div className="chart" style={{ height }} aria-hidden="true">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ left: 0, right: 12, top: 10, bottom: 4 }} barCategoryGap="35%">
          <CartesianGrid stroke="var(--line)" vertical={false} />
          <XAxis dataKey="name" tick={{ fill: 'var(--subtle)', fontSize: 12 }} tickLine={false} axisLine={false} />
          <YAxis width={60} tick={{ fill: 'var(--subtle)', fontSize: 12 }} tickLine={false} axisLine={false} />
          <Tooltip
            cursor={{ fill: 'var(--hover)' }}
            contentStyle={{ background: 'var(--panel)', borderColor: 'var(--line)' }}
          />
          <Bar dataKey="value" radius={[4, 4, 0, 0]} maxBarSize={48} isAnimationActive={false}>
            {data.map((entry, idx) => (
              <Cell key={entry.name + idx} fill={entry.color || 'var(--chart-a)'} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}
