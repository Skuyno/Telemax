export function openChatId(value: unknown): string | undefined {
  if (typeof value !== 'string') return
  if (/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)) return value
}
