local function collect_bufs(node, bufs)
  if node[1] == "leaf" then
    table.insert(bufs, vim.api.nvim_win_get_buf(node[2]))
  else
    for _, child in ipairs(node[2]) do
      collect_bufs(child, bufs)
    end
  end
end

local function invert_layout(node)
  if node[1] == "leaf" then
    return node
  end
  local newtype = node[1] == "row" and "col" or "row"
  local children = {}
  for _, child in ipairs(node[2]) do
    table.insert(children, invert_layout(child))
  end
  return { newtype, children }
end

local function rotate_layout()
  local layout = vim.fn.winlayout()
  local bufs = {}
  collect_bufs(layout, bufs)
  local inverted = invert_layout(layout)
  local i = 1

  local function build(node)
    if node[1] == "leaf" then
      vim.api.nvim_win_set_buf(0, bufs[i])
      i = i + 1
    else
      build(node[2][1])
      for k = 2, #node[2] do
        vim.cmd(node[1] == "row" and "vsplit" or "split")
        build(node[2][k])
      end
    end
  end

  vim.cmd("only")
  build(inverted)
end

vim.keymap.set("n", "<leader>wr", rotate_layout)
