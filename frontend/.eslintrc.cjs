module.exports = {
  root: true,
  env: { browser: true, es2020: true },
  extends: [
    'eslint:recommended',
    'plugin:@typescript-eslint/recommended',
    'plugin:react-hooks/recommended',
  ],
  ignorePatterns: ['dist', '.eslintrc.cjs'],
  parser: '@typescript-eslint/parser',
  plugins: ['react-refresh'],
  rules: {
    // Hot-reload hint only; shadcn's ui/ files and useAuth export helpers
    // next to components on purpose.
    'react-refresh/only-export-components': 'off',
    // The API layer passes loosely-typed JSON through; typing it is separate work.
    '@typescript-eslint/no-explicit-any': 'off',
  },
}
