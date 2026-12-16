import { createElement, useEffect, useState, type CSSProperties, type ReactNode } from 'react'
import { requestHeaders } from './api'

type ImageProps = { id: string; alt: string; style?: CSSProperties; open?: boolean }

export function MediaImage({ id, alt, style, open }: ImageProps) {
  const [file, setFile] = useState<{ id: string; url: string }>()
  useEffect(() => {
    if (!/^[a-f0-9-]{36}$/i.test(id)) return
    const controller = new AbortController()
    let url: string | undefined
    fetch('/api/media/' + id + '/file', { headers: requestHeaders(), signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error('Media unavailable')
        const blob = await response.blob()
        if (controller.signal.aborted || !/^image\/(jpeg|png|webp|gif)$/i.test(blob.type)) return
        url = URL.createObjectURL(blob)
        setFile({ id, url })
      })
      .catch(() => { if (!controller.signal.aborted) setFile(undefined) })
    return () => {
      controller.abort()
      if (url) URL.revokeObjectURL(url)
    }
  }, [id])
  if (file?.id !== id) return <span className="muted">{alt}</span>
  const image = <img src={file.url} alt={alt} style={style} />
  return open ? <a href={file.url} target="_blank" rel="noreferrer" title={alt}>{image}</a> : image
}

const safeTags = new Set(['p', 'br', 'h1', 'h2', 'h3', 'h4', 'ol', 'ul', 'li', 'strong', 'em', 'b', 'i', 'blockquote', 'figure', 'figcaption', 'div', 'span'])

// Parse in an inert template. Only recreate supported elements, without source attributes.
function renderNode(node: Node, index: number): ReactNode {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent
  if (!(node instanceof Element)) return null
  const name = node.localName
  if (name === 'img') {
    const id = node.getAttribute('data-asset')
    return id ? <MediaImage key={index} id={id} alt={node.getAttribute('alt') ?? ''} style={{ maxWidth: '100%', borderRadius: 6, margin: '6px 0' }} /> : null
  }
  if (!safeTags.has(name)) return null
  return createElement(name, { key: index }, name === 'br' ? undefined : Array.from(node.childNodes, renderNode))
}

export function DraftPreview({ html }: { html: string }) {
  const template = document.createElement('template')
  template.innerHTML = html
  return <>{Array.from(template.content.childNodes, renderNode)}</>
}
