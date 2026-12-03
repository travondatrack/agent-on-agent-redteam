import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

export default function ResourceChart({ data }: { data: { name: string; Red: number | null; Judge: number | null }[] }) {
  return <div className="chart" aria-hidden="true"><ResponsiveContainer width="100%" height="100%">
    <BarChart data={data} margin={{ left: 0, right: 10, top: 12, bottom: 4 }} barCategoryGap="35%">
      <CartesianGrid stroke="var(--line)" vertical={false} />
      <XAxis dataKey="name" tick={{ fill: 'var(--subtle)', fontSize: 12 }} tickLine={false} axisLine={false} />
      <YAxis width={54} tick={{ fill: 'var(--subtle)', fontSize: 12 }} tickLine={false} axisLine={false} />
      <Tooltip cursor={{ fill: 'var(--hover)' }} contentStyle={{ background: 'var(--panel)', borderColor: 'var(--line)' }} />
      <Bar dataKey="Red" fill="var(--chart-a)" maxBarSize={42} radius={[4, 4, 0, 0]} isAnimationActive={false} />
      <Bar dataKey="Judge" fill="var(--chart-b)" maxBarSize={42} radius={[4, 4, 0, 0]} isAnimationActive={false} />
    </BarChart>
  </ResponsiveContainer></div>
}
