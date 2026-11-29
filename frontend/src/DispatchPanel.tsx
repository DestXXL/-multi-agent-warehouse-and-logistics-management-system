import { NODE_SPACING_M } from './units'
import { useState, type FormEvent } from 'react'
import './dispatch.css'
import AIControl, { type AIState } from './AIControl'

type Metrics = {
  completed: number
  ticks: number
  distance_m: number
  distance: number
  waiting: number
  queue_wait: number
  requests: number
  tokens: number
  fallbacks: number
}

export type DispatchState = {
  mode: 'rules' | 'model' | 'demo'
  ai?: AIState
  agents?: { id: string; task: string | null; status: string; llm: boolean }[]
  model_available: boolean
  metrics: Metrics
  decisions: {
    role: string
    revision: number
    source: 'model' | 'fallback' | 'rules' | 'demo'
    reason: string
    selected: string[]
    options: Record<string, unknown>
    batches?: Record<string, string[]>
    selected_batch?: string
    tick: number
  }[]
}

type Answer = { answer: string | null; facts: string[]; tick: number; source?: string; error?: string }
type ComparisonRun = Metrics & {
  source: string
  overdue: number
  elapsed_ms: number
  model_decisions: number
  accepted_decisions: number
  deliveries: Record<string, { due_tick: number | null; delivery_tick: number | null }>
}
type Comparison = { batch: ComparisonRun; rules: ComparisonRun; model: ComparisonRun; scenario: 'shift_template' | 'demo' }

const metrics: [keyof Metrics, string][] = [
  ['completed', 'Выполнено заказов'], ['ticks', 'Такты смены'], ['distance_m', 'Пройдено, м'],
  ['waiting', 'Ожидание техники, такты'], ['queue_wait', 'Ожидание заказов, такты'],
  ['requests', 'Запросы к модели'], ['tokens', 'Токены по отчёту провайдера'], ['fallbacks', 'Переходы на правила'],
]
const roles: Record<string, string> = { manager: 'Назначение', zone: 'Проезды', storage: 'Размещение' }
const sources = { demo: 'Демонстрация без LLM', model: 'Модель', rules: 'Правила', fallback: 'Резервный алгоритм' }

export default function DispatchPanel({ api, dispatch, disabled, onMode, targets }: {
  api: string
  dispatch: DispatchState
  disabled: boolean
  onMode: (mode: DispatchState['mode']) => void
  targets: string[]
}) {
  const [answer, setAnswer] = useState<Answer>()
  const [comparison, setComparison] = useState<Comparison>()
  const [pending, setPending] = useState('')
  const [error, setError] = useState('')

  async function request<T>(action: string, body?: unknown): Promise<T> {
    const response = await fetch(`${api}/api/dispatch/${action}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })
    const result = await response.json()
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Запрос не выполнен.')
    return result
  }

  async function run(action: string, operation: () => Promise<void>) {
    setPending(action)
    setError('')
    try { await operation() }
    catch (problem) { setError(problem instanceof Error ? problem.message : 'Нет связи с сервером.') }
    finally { setPending('') }
  }

  function ask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const x = String(data.get('x'))
    const y = String(data.get('y'))
    if (Boolean(x) !== Boolean(y)) {
      setError('Укажите обе координаты предполагаемого перекрытия.')
      return
    }
    void run('ask', async () => setAnswer(await request<Answer>('ask', {
      question: data.get('question'), target: data.get('target') || null,
      closure: x && y ? [Number(x), Number(y)] : null,
    })))
  }

  return <div className="dispatch-panel">
    <div className="dispatch-actions">
      <label>Планирование <select value={dispatch.mode} disabled={disabled}
        onChange={event => onMode(event.target.value as DispatchState['mode'])}>
        <option value="rules">Алгоритмы</option><option value="demo">Демонстрация без LLM</option>
        <option value="model" disabled={!dispatch.model_available}>Модель</option>
      </select></label>
      {!dispatch.model_available && <small>Для режима модели укажите ключ на сервере.</small>}
    </div>
    {dispatch.ai && <AIControl api={api} ai={dispatch.ai} disabled={disabled} mode={dispatch.mode} agents={dispatch.agents ?? []} />}
    <h3>Применённые решения склада</h3>
    {!dispatch.decisions.length && <p>Решения по вариантам появятся после начала смены.</p>}
    {dispatch.decisions.map((decision, index) => <details key={`${decision.role}-${decision.revision}-${index}`} open={index === 0}>
      <summary>{roles[decision.role] ?? decision.role} · {sources[decision.source]} · такт {decision.tick}</summary>
      <p>{decision.reason}</p>
      {decision.batches && <ul>{Object.entries(decision.batches).map(([plan, assignments]) => <li key={plan}>
        {plan}{decision.selected_batch === plan ? ' · выбран' : ''} – {assignments.join(', ')}
      </li>)}</ul>}
      <ul>{Object.entries(decision.options).map(([id, option]) => <li key={id}>
        <strong>{id}{decision.selected.includes(id) ? ' · выбран' : ''}</strong>
        <p>{describeOption(option)}</p>
      </li>)}</ul>
    </details>)}
    <h3>Помощник диспетчера</h3>
    <form className="dispatch-form" onSubmit={ask}>
      <label>Вопрос<input name="question" required maxLength={500} placeholder="Почему заказ ждёт?" /></label>
      <label>Заказ или техника <select name="target"><option value="">Весь склад</option>
        {targets.map(id => <option key={id}>{id}</option>)}
      </select></label>
      <div className="dispatch-actions">
        <label>Перекрытие X <input name="x" type="number" min={0} /></label>
        <label>Y <input name="y" type="number" min={0} /></label>
      </div>
      <button className="secondary-button" disabled={disabled || Boolean(pending)}>{pending === 'ask' ? 'Получаем ответ…' : 'Спросить'}</button>
    </form>
    {answer && <div aria-live="polite">
      <strong>{answer.source === 'demo' ? 'Демонстрационный ответ' : answer.answer ? 'Ответ LLM по снимку склада' : 'Факты без LLM'}</strong>
      {answer.error && <p>{answer.error}</p>}
      {answer.answer && <p>{answer.answer}</p>}
      <strong>Данные склада · такт {answer.tick}</strong>
      <ul>{answer.facts.map((fact, index) => <li key={index}>{fact}</li>)}</ul>
    </div>}
    <h3>Сравнение на одинаковом сценарии</h3>
    <p>Три прогона используют отдельные копии начального склада и автоматически подтверждают действия водителя.</p>
    <button className="secondary-button" disabled={disabled || (!dispatch.model_available && dispatch.mode !== 'demo') || Boolean(pending)}
      onClick={() => void run('compare', async () => setComparison(await request<Comparison>('compare')))}>
      {pending === 'compare' ? 'Сравниваем…' : dispatch.mode === 'demo' ? 'Сравнить демонстрацию и алгоритмы' : 'Сравнить модель и алгоритмы'}
    </button>
    {comparison && <p>
      {comparison.scenario === 'shift_template' ? 'Начальные заказы смены.' : 'Демосценарий с временным перекрытием.'}{' '}
      {comparison.model.model_decisions != null && <>Принято решений: {comparison.model.accepted_decisions} из {comparison.model.model_decisions}.{' '}</>}
      Просрочено заказов – правила {comparison.rules.overdue}, первый план {comparison.batch?.overdue ?? '–'}, выбранный режим {comparison.model.overdue}. Время прогона: правила {comparison.rules.elapsed_ms} мс, {comparison.model.source === 'demo' ? 'демонстрация' : 'модель'} {comparison.model.elapsed_ms} мс.
    </p>}
    <div className="ai-table-wrap" role="region" aria-label="Показатели симуляции" tabIndex={0}><table>
      <thead><tr><th>Показатель</th><th>Текущая смена</th>{comparison && <><th>Правила</th><th>Первый план</th><th>{comparison.model.source === 'demo' ? 'Демонстрация' : 'Модель'}</th></>}</tr></thead>
      <tbody>{metrics.map(([key, label]) => <tr key={key}><th scope="row">{label}</th>
        <td>{dispatch.metrics[key]}</td>{comparison && <><td>{comparison.rules[key]}</td><td>{comparison.batch?.[key] ?? '–'}</td><td>{comparison.model[key]}</td></>}
      </tr>)}</tbody>
    </table></div>
    {comparison?.rules.deliveries && <details>
      <summary>Сроки доставки по заказам</summary>
      <div className="ai-table-wrap" role="region" aria-label="Сроки доставки по заказам" tabIndex={0}><table>
        <thead><tr><th>Заказ</th><th>Срок, такт</th><th>Правила</th><th>Первый план</th><th>{comparison.model.source === 'demo' ? 'Демонстрация' : 'Модель'}</th></tr></thead>
        <tbody>{Object.entries(comparison.rules.deliveries).map(([id, row]) => <tr key={id}>
          <th scope="row">{id}</th><td>{row.due_tick ?? 'Без срока'}</td>
          <td>{row.delivery_tick ?? 'Не доставлен'}</td>
          <td>{comparison.batch?.deliveries[id]?.delivery_tick ?? 'Не доставлен'}</td>
          <td>{comparison.model.deliveries[id]?.delivery_tick ?? 'Не доставлен'}</td>
        </tr>)}</tbody>
      </table></div>
    </details>}
    {error && <p className="error-banner" role="alert">{error}</p>}
  </div>
}

function describeOption(value: unknown): string {
  if (Array.isArray(value)) return value.map(row => {
    const evidence = [
      `${row.quantity} шт.`,
      `${Number(row.distance_to_shipping_cells) * NODE_SPACING_M} м до отгрузки`,
      `${row.packages_already_stored} шт. уже хранится`,
      `${row.previously_picked_packages} шт. отобрано ранее`,
    ].join(' · ')
    return `${row.address} · ${evidence}`
  }).join('; ')
  const option = value as Record<string, unknown>
  if (typeof option.robot === 'string') {
    const pickups = Object.entries((option.pickups ?? {}) as Record<string, number>)
      .map(([address, count]) => `${address} · ${count} шт.`).join(', ')
    return [option.robot, typeof option.distance === 'number' ? `${Number(option.distance) * NODE_SPACING_M} м` : null, pickups].filter(Boolean).join(' · ')
  }
  const route = `${option.passes} · ${Number(option.passage_cells) * NODE_SPACING_M} м`
  return option.yields ? `${option.yields} уступает у (${option.wait_cell}) · ${route}` : route
}
