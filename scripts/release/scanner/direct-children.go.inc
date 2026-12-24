
// BYQ: resolve a literal directory once. The normal parent-basename
// search enumerates unrelated directories and reverse pnpm links.
func (r *ContainerImageSquash) byqGlob(pattern string) ([]stereoscopeFile.Resolution, error) {
	search := r.img.SquashedSearchContext
	upstream := func() ([]stereoscopeFile.Resolution, error) {
		return search.SearchByGlob(pattern, filetree.FollowBasenameLinks)
	}
	dir, ok := strings.CutSuffix(pattern, "/*")
	if !ok || !path.IsAbs(dir) || path.Clean(dir) != dir || strings.ContainsAny(dir, "*?[]{}\\") {
		return upstream()
	}
	children, err := r.img.SquashedTree().ListPaths(stereoscopeFile.Path(dir))
	if err != nil || len(children) == 0 {
		return upstream()
	}
	results := make(stereoscopeFile.Resolutions, 0, len(children))
	for _, child := range children {
		ref, err := search.SearchByPath(string(child), filetree.FollowBasenameLinks)
		if err != nil {
			return upstream()
		}
		if ref != nil && ref.HasReference() {
			results = append(results, *ref)
		}
	}
	// Real paths first, as in SearchByGlob. Leave metadata checks,
	// link resolution and reference deduplication to FilesByGlob.
	sort.Sort(results)
	return results, nil
}
