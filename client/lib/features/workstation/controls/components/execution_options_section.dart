import 'package:flutter/material.dart';
import 'package:omniscribe_client/core/theme/app_colors.dart';
import 'package:omniscribe_client/core/theme/app_typography.dart';
import 'package:omniscribe_client/features/workstation/process_settings.dart';
import 'package:omniscribe_client/shared/widgets/app_card.dart';
import 'package:omniscribe_client/shared/widgets/app_select.dart';
import 'package:omniscribe_client/shared/widgets/app_toggle.dart';

/// Subwidget for configuring grounded OCR execution options including target
/// model, grounded VLM protocol profile, text-layer verification, DPI, and
/// concurrency.
class ExecutionOptionsSection extends StatefulWidget {
  const ExecutionOptionsSection({
    super.key,
    required this.settings,
    required this.onSettingsChanged,
  });

  final ProcessSettings settings;
  final ValueChanged<ProcessSettings> onSettingsChanged;

  @override
  State<ExecutionOptionsSection> createState() =>
      _ExecutionOptionsSectionState();
}

class _ExecutionOptionsSectionState extends State<ExecutionOptionsSection> {
  bool _isExpanded = false;

  static const List<({String id, String label, String subtitle})> _knownModels =
      [
    (
      id: 'datalab-to/chandra-ocr-2',
      label: 'Chandra OCR 2 (Datalab)',
      subtitle:
          'Default Surya-free grounded VLM — 90+ languages, tables, handwriting',
    ),
    (
      id: 'PaddlePaddle/PaddleOCR-VL',
      label: 'PaddleOCR-VL (0.9B)',
      subtitle: 'Apache 2.0 compact VLM with top OmniDocBench accuracy',
    ),
    (
      id: 'zai-org/GLM-OCR',
      label: 'GLM-OCR (0.9B)',
      subtitle: 'MIT-licensed fast OCR VLM for Ollama, LM Studio & vLLM',
    ),
    (
      id: 'lightonai/LightOnOCR-2-1B-bbox',
      label: 'LightOnOCR-2 1B (BBox)',
      subtitle: 'Ultra-fast Apache 2.0 end-to-end grounded OCR VLM',
    ),
    (
      id: 'deepseek-ai/DeepSeek-OCR-2',
      label: 'DeepSeek-OCR-2 (3B MoE)',
      subtitle: 'DeepEncoder V2 grounded markdown & math OCR (vLLM)',
    ),
    (
      id: 'rednote-hilab/dots.ocr',
      label: 'dots.ocr (1.7B)',
      subtitle: 'MIT multilingual layout + OCR JSON VLM',
    ),
    (
      id: 'qwen/qwen3-vl-8b',
      label: 'Qwen3-VL 8B',
      subtitle: 'General-purpose grounded vision-language model',
    ),
    (
      id: 'google/gemini-2.5-flash',
      label: 'Gemini 2.5 Flash',
      subtitle: 'High-speed cloud multimodal reasoning',
    ),
    (
      id: 'openai/gpt-4o-mini',
      label: 'GPT-4o mini',
      subtitle: 'Efficient multimodal cloud processing',
    ),
  ];

  static const List<({String id, String label, String subtitle})>
      _knownProfiles = [
    (
      id: 'auto',
      label: 'Auto-detect from Model',
      subtitle: 'Selects native prompt and parser automatically',
    ),
    (
      id: 'chandra',
      label: 'Chandra HTML (0-1000)',
      subtitle: 'Datalab Chandra OCR 2 <div data-bbox> layout',
    ),
    (
      id: 'deepseek_ocr',
      label: 'DeepSeek Grounding (0-999)',
      subtitle: '<|ref|>/<|det|> markdown grounding tags',
    ),
    (
      id: 'lighton_ocr',
      label: 'LightOnOCR-2 (0-1000)',
      subtitle: '![label](x1,y1,x2,y2) grounding tags',
    ),
    (
      id: 'paddleocr_vl',
      label: 'PaddleOCR-VL (0-1000)',
      subtitle: '<|LOC_nnn|> tokens or structured JSON',
    ),
    (
      id: 'glm_ocr',
      label: 'GLM-OCR (0-1000)',
      subtitle: 'layout_details / bbox_2d JSON output',
    ),
    (
      id: 'dots_ocr',
      label: 'dots.ocr (0-1000)',
      subtitle: '[{bbox, category, text}] JSON layout',
    ),
    (
      id: 'qwen_vl',
      label: 'Qwen-VL JSON',
      subtitle: 'Line-level bbox_2d JSON array',
    ),
    (
      id: 'generic_json',
      label: 'Generic Grounded JSON',
      subtitle: 'Fallback for OpenAI / Gemini / Claude VLMs',
    ),
  ];

  @override
  Widget build(BuildContext context) {
    final colors = context.colors;
    final s = widget.settings;

    final currentModel =
        s.model.isNotEmpty ? s.model : 'datalab-to/chandra-ocr-2';
    final hasCurrentInKnown = _knownModels.any((m) => m.id == currentModel);

    final modelItems = [
      if (!hasCurrentInKnown && currentModel.isNotEmpty)
        AppSelectItem<String>(
          value: currentModel,
          label: currentModel,
          subtitle: 'Active runtime model',
        ),
      ..._knownModels.map(
        (m) => AppSelectItem<String>(
          value: m.id,
          label: m.label,
          subtitle: m.subtitle,
        ),
      ),
    ];

    final currentProfile =
        (s.groundedProfile != null && s.groundedProfile!.isNotEmpty)
            ? s.groundedProfile!
            : 'auto';

    return AppCard(
      padding: AppCardPadding.sm,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          InkWell(
            onTap: () => setState(() => _isExpanded = !_isExpanded),
            borderRadius: BorderRadius.circular(4),
            child: Padding(
              padding: const EdgeInsets.all(6),
              child: Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  Flexible(
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Icon(
                          Icons.settings_input_component_rounded,
                          size: 14,
                          color: colors.textMuted,
                        ),
                        const SizedBox(width: 6),
                        Flexible(
                          child: Text(
                            'ADVANCED PIPELINE OPTIONS',
                            overflow: TextOverflow.ellipsis,
                            style: AppTypography.micro(
                              color: colors.textMuted,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 4),
                  Icon(
                    _isExpanded
                        ? Icons.expand_less_rounded
                        : Icons.expand_more_rounded,
                    size: 18,
                    color: colors.textMuted,
                  ),
                ],
              ),
            ),
          ),
          if (_isExpanded) ...[
            const SizedBox(height: 6),
            Container(
              padding: const EdgeInsets.all(10),
              decoration: BoxDecoration(
                color: colors.cardRaised,
                borderRadius: BorderRadius.circular(6),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  // 1. Target Model Dropdown
                  AppSelect<String>(
                    label: 'Target Model',
                    value: currentModel,
                    items: modelItems,
                    onChanged: (model) {
                      if (model != null && model.isNotEmpty) {
                        widget.onSettingsChanged(s.copyWith(model: model));
                      }
                    },
                  ),
                  const SizedBox(height: 10),

                  // 2. Grounded VLM Protocol Profile
                  AppSelect<String>(
                    label: 'Grounded VLM Profile',
                    value: currentProfile,
                    items: _knownProfiles
                        .map(
                          (p) => AppSelectItem<String>(
                            value: p.id,
                            label: p.label,
                            subtitle: p.subtitle,
                          ),
                        )
                        .toList(),
                    onChanged: (profile) {
                      if (profile == null || profile == 'auto') {
                        widget.onSettingsChanged(
                          s.copyWith(clearGroundedProfile: true),
                        );
                      } else {
                        widget.onSettingsChanged(
                          s.copyWith(groundedProfile: profile),
                        );
                      }
                    },
                  ),
                  const SizedBox(height: 10),

                  // 3. PDF Text Layer Verification Toggle
                  AppToggle(
                    label: 'PDF Text Layer Verification',
                    subtitle:
                        'Cross-checks grounded VLM text against embedded digital PDF streams',
                    value: s.textLayerRecall,
                    onChanged: (v) => widget.onSettingsChanged(
                      s.copyWith(textLayerRecall: v),
                    ),
                  ),
                  const SizedBox(height: 10),

                  // 4. Spellcheck Selector
                  AppSelect<SpellcheckMode>(
                    label: 'Spellcheck',
                    value: s.spellcheck,
                    items: const [
                      AppSelectItem(value: SpellcheckMode.none, label: 'None'),
                      AppSelectItem(
                          value: SpellcheckMode.enUS, label: 'English (US)'),
                      AppSelectItem(value: SpellcheckMode.ar, label: 'Arabic'),
                      AppSelectItem(value: SpellcheckMode.de, label: 'German'),
                      AppSelectItem(value: SpellcheckMode.es, label: 'Spanish'),
                      AppSelectItem(value: SpellcheckMode.fr, label: 'French'),
                    ],
                    onChanged: (mode) {
                      if (mode != null) {
                        widget.onSettingsChanged(s.copyWith(spellcheck: mode));
                      }
                    },
                  ),
                  const SizedBox(height: 10),

                  // 5. DPI Slider
                  Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        mainAxisAlignment: MainAxisAlignment.spaceBetween,
                        children: [
                          Flexible(
                            child: Text(
                              'Raster DPI',
                              style: AppTypography.labelMedium(
                                color: colors.textPrimary,
                              ).copyWith(fontWeight: FontWeight.w600),
                              overflow: TextOverflow.ellipsis,
                            ),
                          ),
                          const SizedBox(width: 8),
                          Text(
                            '${s.dpi} DPI',
                            style: AppTypography.codeSmall(
                              color: colors.brand,
                            ).copyWith(fontWeight: FontWeight.w600),
                          ),
                        ],
                      ),
                      SliderTheme(
                        data: SliderThemeData(
                          activeTrackColor: colors.brand,
                          inactiveTrackColor: colors.card,
                          thumbColor: colors.brand,
                          overlayColor: colors.brand.withValues(alpha: 0.15),
                          trackHeight: 3,
                          thumbShape: const RoundSliderThumbShape(
                              enabledThumbRadius: 6),
                        ),
                        child: Slider(
                          value: s.dpi.toDouble(),
                          min: 150,
                          max: 400,
                          divisions: 25,
                          onChanged: (val) {
                            widget.onSettingsChanged(
                                s.copyWith(dpi: val.round()));
                          },
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),

                  // 6. Page Concurrency Slider
                  Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        mainAxisAlignment: MainAxisAlignment.spaceBetween,
                        children: [
                          Flexible(
                            child: Text(
                              'Page Concurrency',
                              style: AppTypography.labelMedium(
                                color: colors.textPrimary,
                              ).copyWith(fontWeight: FontWeight.w600),
                              overflow: TextOverflow.ellipsis,
                            ),
                          ),
                          const SizedBox(width: 8),
                          Text(
                            '${s.concurrency} workers',
                            style: AppTypography.codeSmall(
                              color: colors.brand,
                            ).copyWith(fontWeight: FontWeight.w600),
                          ),
                        ],
                      ),
                      SliderTheme(
                        data: SliderThemeData(
                          activeTrackColor: colors.brand,
                          inactiveTrackColor: colors.card,
                          thumbColor: colors.brand,
                          overlayColor: colors.brand.withValues(alpha: 0.15),
                          trackHeight: 3,
                          thumbShape: const RoundSliderThumbShape(
                              enabledThumbRadius: 6),
                        ),
                        child: Slider(
                          value: s.concurrency.toDouble(),
                          min: 1,
                          max: 16,
                          divisions: 15,
                          onChanged: (val) {
                            widget.onSettingsChanged(
                                s.copyWith(concurrency: val.round()));
                          },
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 10),

                  // 7. Async Background Queue Toggle
                  AppToggle(
                    label: 'Background Queue (Async)',
                    value: s.useAsync,
                    onChanged: (v) =>
                        widget.onSettingsChanged(s.copyWith(useAsync: v)),
                  ),
                ],
              ),
            ),
          ],
        ],
      ),
    );
  }
}
