<script setup>
import { computed, onBeforeUnmount, onMounted, ref, useId } from 'vue'
import { Minus, Plus } from 'lucide-vue-next'
import { group, layout } from './graph'

const props = defineProps({ nodes: Array, edges: Array, selected: String, labels: Object, instances: Boolean })
const emit = defineEmits(['select'])
const zoom = defineModel()
const arrow = useId() + '-arrow'
const graph = computed(() => group(props.nodes, props.edges, props.instances))
const plane = computed(() => layout(graph.value))
const canvas = ref()
const viewport = ref(0)
const scale = computed(() => Math.min(1, Math.max(.76, viewport.value / plane.value.width)) * zoom.value / 100)
const observer = new ResizeObserver(([entry]) => { viewport.value = entry.contentRect.width })
onMounted(() => observer.observe(canvas.value))
onBeforeUnmount(() => observer.disconnect())
const paths = computed(() => graph.value.links.map(link => {
  const a = plane.value.blocks.get(link.source)
  const b = plane.value.blocks.get(link.target)
  const right = b.x > a.x
  const sx = a.x + (right ? 184 : 0)
  const ex = b.x + (right ? 0 : 184)
  const sy = a.y + (right ? 33 : 48)
  const ey = b.y + (right ? 33 : 48)
  if (a.x === b.x) {
    return { ...link, d: 'M' + sx + ' ' + sy + ' h-16 V' + (ey - 24) + ' h16', x: sx - 16, y: (sy + ey - 24) / 2 }
  }
  const x = (sx + ex) / 2
  return { ...link, d: 'M' + sx + ' ' + sy + ' C' + x + ' ' + sy + ' ' + x + ' ' + ey + ' ' + ex + ' ' + ey, x, y: (sy + ey) / 2 }
}))

function caption(link) {
  return link.parts.map(row => [props.labels[row.kind] ?? row.kind,
    props.labels[row.state] ?? row.state, '×' + row.count].filter(Boolean).join(' ')).join(' · ')
}

function identify(key) {
  return (key.startsWith('i') ? props.labels.instance : props.labels.task) + ' #' + key.slice(1)
}

function pick(block) {
  const current = block.nodes.findIndex(node => node.task_id === props.selected)
  emit('select', block.nodes[(current + 1) % block.nodes.length])
}
</script>

<template>
  <div class="graph-zoom">
    <button :aria-label="labels.zoomOut" :disabled="zoom <= 50" @click="zoom -= 25"><Minus /></button>
    <output>{{ zoom }}%</output>
    <button :aria-label="labels.zoomIn" :disabled="zoom >= 200" @click="zoom += 25"><Plus /></button>
  </div>
  <div ref="canvas" class="diagram" data-testid="diagram" tabindex="0" :aria-label="instances ? labels.instances : labels.tasks">
    <svg :width="plane.width * scale" :height="plane.height * scale"
      :viewBox="[0,0,plane.width,plane.height].join(' ')" xmlns="http://www.w3.org/2000/svg">
      <defs><marker :id="arrow" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto">
        <path d="M0,0 L8,4 0,8 Z" fill="#427c70" />
      </marker></defs>
      <g v-for="path in paths" :key="path.key">
        <title>{{ identify(path.source) }} → {{ identify(path.target) }} · {{ caption(path) }}</title>
        <path :d="path.d" stroke="#427c70" stroke-width="1.6" fill="none"
          :stroke-dasharray="path.parts[0].kind === 'delegate' ? null : '4 3'" :marker-end="'url(#' + arrow + ')'" />
        <text :x="path.x" :y="path.y - 6" class="weight">×{{ path.count }}</text>
      </g>
      <g v-for="[key, block] in plane.blocks" :key="key" role="button" tabindex="0" class="node"
        :class="{ selected: block.nodes.some(node => node.task_id === selected) }"
        :aria-label="identify(key) + ' ' + block.nodes[0].name" :transform="'translate(' + block.x + ',' + block.y + ')'"
        @click="pick(block)" @keydown.enter.prevent="pick(block)" @keydown.space.prevent="pick(block)">
        <title>{{ block.nodes.map(node => node.name + ' #' + node.task_id).join(' · ') }}</title>
        <rect width="184" height="80" rx="12" />
        <text x="13" y="22" :textLength="identify(key).length > 23 ? 158 : undefined"
          lengthAdjust="spacingAndGlyphs">{{ identify(key) }}</text>
        <text class="name" x="13" y="45">{{ [...block.nodes[0].name].slice(0,9).join('') }}{{ block.nodes[0].name.length > 9 ? '…' : '' }}</text>
        <text x="13" y="65">{{ block.nodes.length > 1 ? labels.cards + ' ×' + block.nodes.length
          : labels[block.nodes[0].state] || block.nodes[0].state }}</text>
      </g>
    </svg>
  </div>
  <h3>{{ labels.directions }}</h3>
  <p v-if="!paths.length" class="explanation">{{ labels.noEdges }}</p>
  <ul class="link-list">
    <li v-for="link of paths" :key="link.key">
      <strong>{{ identify(link.source) }} → {{ identify(link.target) }}</strong>
      <span>{{ caption(link) }}</span>
    </li>
  </ul>
</template>

<style scoped>
.graph-zoom { display: flex; align-items: center; justify-content: flex-end; gap: 6px; }
output { font-size: 13px; font-variant-numeric: tabular-nums; min-width: 42px; text-align: center; }
.diagram { overflow: auto; max-height: 44dvh; border: 1px solid var(--border); border-radius: 12px; background: radial-gradient(#dce9e6 .8px, transparent 1px) 0 0 / 16px 16px #f8fbfa; }
.diagram svg { display: block; margin-inline: auto; max-width: none; }
text { font-size: 12px; fill: #4f6b65; }
.weight { text-anchor: middle; paint-order: stroke; stroke: white; stroke-width: 4px; }
.node { cursor: pointer; outline: none; }
.node rect { fill: white; stroke: #c6dcd8; }
.node.selected rect { fill: #e5f6f0; stroke: #007664; stroke-width: 2px; }
.node:hover rect, .node:focus-visible rect { stroke: #1568a6; stroke-width: 3px; }
.name { fill: #123832; font-size: 15px; font-weight: 600; }
h3 { margin: 16px 0 8px; font-size: 15px; }
.link-list { list-style: none; padding: 0; margin: 0; line-height: 1.65; font-size: 13px; }
.link-list li { display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline; margin-block: 4px; }
.link-list span { color: var(--secondary); }
</style>
