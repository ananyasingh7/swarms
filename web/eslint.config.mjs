// ABOUTME: ESLint flat config using Next's core-web-vitals rules.
import { dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { FlatCompat } from '@eslint/eslintrc'

const compat = new FlatCompat({ baseDirectory: dirname(fileURLToPath(import.meta.url)) })

export default [
  { ignores: ['.next/**', 'out/**', 'node_modules/**'] },
  ...compat.extends('next/core-web-vitals'),
]
