	// BYQ: resolve a literal directory once. The normal parent-basename
	// search enumerates unrelated directories and reverse pnpm links.
	// Keep the original search for nonliteral, recursive and compound globs.
	if len(patterns) == 1 && strings.HasSuffix(patterns[0], "/*") {
		dir := strings.TrimSuffix(patterns[0], "/*")
		if path.IsAbs(dir) && path.Clean(dir) == dir && !strings.ContainsAny(dir, "*?[]{}\\\\") {
			children, err := r.img.SquashedTree().ListPaths(stereoscopeFile.Path(dir))
			if err == nil && len(children) > 0 {
				names := make([]string, 0, len(children))
				for _, child := range children {
					names = append(names, string(child))
				}
				slices.Sort(names)
				// Use the existing path resolver for links, metadata,
				// directory filtering and duplicate file references.
				if locations, lookupErr := r.FilesByPath(names...); lookupErr == nil {
					return locations, nil
				}
			}
		}
	}
