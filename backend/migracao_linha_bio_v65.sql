-- v65 — a linha BIO no cadastro de produtos
--
-- Venda da Biomedical faturada pela MSB: conta no faturamento total e não
-- entra em meta nenhuma. O código já trata a linha (commit 3ba7009), mas
-- `produtos.linha` tem um CHECK que só aceita as três linhas com meta, e o
-- cadastro dos produtos dela esbarra nele:
--
--   new row for relation "produtos" violates check constraint
--   "produtos_linha_check"
--
-- A trava está certa em existir — ela é o que impede alguém digitar "VASC" e
-- sumir com a venda de um relatório. O que ela não sabia é que existe uma
-- quarta linha legítima, sem meta.
--
-- Rodar no SQL Editor do Supabase. Não mexe em nenhuma linha existente.

ALTER TABLE produtos DROP CONSTRAINT IF EXISTS produtos_linha_check;

ALTER TABLE produtos
  ADD CONSTRAINT produtos_linha_check
  CHECK (linha IS NULL OR linha IN ('URO', 'VASCULAR', 'REALCLOSURE', 'BIO'));

-- Conferência: deve devolver as quatro linhas aceitas e nenhuma violação.
-- SELECT linha, count(*) FROM produtos GROUP BY linha ORDER BY 1;
