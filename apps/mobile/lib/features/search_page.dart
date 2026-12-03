/// 跨会话搜索：以前聊过什么，一句话找回来。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/models.dart';
import '../main.dart';

class SearchPage extends StatefulWidget {
  const SearchPage({super.key});

  @override
  State<SearchPage> createState() => _SearchPageState();
}

class _SearchPageState extends State<SearchPage> {
  final _query = TextEditingController();
  List<SearchHit> _hits = [];
  bool _loading = false;
  bool _searched = false;
  String? _error;

  @override
  void dispose() {
    _query.dispose();
    super.dispose();
  }

  Future<void> _search() async {
    final text = _query.text.trim();
    if (text.isEmpty) return;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final hits = await api.search(text);
      if (!mounted) return;
      setState(() {
        _hits = hits;
        _loading = false;
        _searched = true;
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _error = '$exc';
        _loading = false;
        _searched = true;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('搜索')),
      body: Column(
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(s16, s8, s16, s8),
            child: Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: _query,
                    textInputAction: TextInputAction.search,
                    onSubmitted: (_) => _search(),
                    decoration: const InputDecoration(hintText: '关键词，两个汉字起'),
                    style: tBody(),
                  ),
                ),
                const SizedBox(width: s8),
                GhostButton(_loading ? '搜…' : '搜索',
                    onPressed: _loading ? null : _search),
              ],
            ),
          ),
          Expanded(
            child: ListView(
              padding: const EdgeInsets.fromLTRB(s16, 0, s16, 96),
              children: [
                if (_error != null) ErrBox(_error!, onRetry: _search),
                if (_searched && _hits.isEmpty && _error == null)
                  const EmptyState('没找到', hint: '换一个更具体的关键词试试。'),
                for (final hit in _hits)
                  CardBox(
                    flat: true,
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          children: [
                            TinyTag(hit.role == 'user' ? '你' : '她'),
                            const SizedBox(width: s4),
                            Expanded(
                              child: Text(hit.title,
                                  style: tMeta().copyWith(color: Tone.muted),
                                  overflow: TextOverflow.ellipsis),
                            ),
                          ],
                        ),
                        const SizedBox(height: s8),
                        Text(hit.snippet, style: tLabel()),
                      ],
                    ),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}
