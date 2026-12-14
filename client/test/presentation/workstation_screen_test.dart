import 'dart:typed_data';

import 'package:flutter/material.dart';
// Wave 16 / flutter_riverpod 3.4: ``Override`` is no longer re-exported from
// the top-level ``flutter_riverpod`` barrel; it lives in ``misc.dart`` now.
// Importing it explicitly here keeps the ``List<Override> overrides = const []``
// parameter type-annotatable for downstream consumers of this helper.
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_riverpod/misc.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:mocktail/mocktail.dart';
import 'package:omniscribe_client/features/workstation/bbox_item.dart';
import 'package:omniscribe_client/features/workstation/process_settings.dart';
import 'package:omniscribe_client/features/workstation/document_selection_notifier.dart';
import 'package:omniscribe_client/shared/providers/repository_providers.dart';
import 'package:omniscribe_client/features/workstation/workstation_notifier.dart';
import 'package:omniscribe_client/features/workstation/ocr_repository.dart';
import 'package:omniscribe_client/core/theme/app_theme.dart';
import 'package:omniscribe_client/features/workstation/canvas/bbox_inspector.dart';
import 'package:omniscribe_client/features/workstation/controls/page_strip.dart';
import 'package:omniscribe_client/features/workstation/controls/right_control_dock.dart';
import 'package:omniscribe_client/features/workstation/progress/bottom_progress_dock.dart';
import 'package:omniscribe_client/features/workstation/workstation_screen.dart';

class _MockOcrRepository extends Mock implements OcrRepository {}

const _invoiceBBox = BBoxItem(
  blockId: 'p0_b1',
  page: 0,
  block: 1,
  bbox: [0.1, 0.1, 0.5, 0.3],
  text: 'Invoice Title',
  confidence: 0.95,
);

void _loadDocumentWithBBox(WorkstationNotifier notifier) {
  notifier.loadDocument(
    Uint8List.fromList([1, 2, 3, 4]),
    'contract.pdf',
    pageCount: 3,
  );
  notifier.setBBoxes(0, const [_invoiceBBox]);
}

void main() {
  Widget buildWorkstationTest({
    OcrRepository? ocrRepository,
    List<Override> overrides = const [],
  }) {
    final mockOcr = ocrRepository ?? _MockOcrRepository();
    if (ocrRepository == null) {
      when(() => (mockOcr as _MockOcrRepository).renderDocumentPagePreview(
            fileBytes: any(named: 'fileBytes'),
            filename: any(named: 'filename'),
            pageIndex: any(named: 'pageIndex'),
          )).thenAnswer((_) async => null);
    }

    return ProviderScope(
      overrides: [
        ocrRepositoryProvider.overrideWithValue(mockOcr),
        ...overrides,
      ],
      child: MaterialApp(
        theme: AppTheme.darkTheme,
        home: const Scaffold(
          body: WorkstationScreen(),
        ),
      ),
    );
  }

  setUpAll(() {
    registerFallbackValue(const ProcessSettings());
    registerFallbackValue(Uint8List(0));
  });

  group('WorkstationScreen Widget Tests', () {
    testWidgets('Renders initial dropzone when no document is loaded',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      expect(find.text('OmniScribe'), findsOneWidget);
      expect(find.text('GPU-Accelerated Document Workstation'), findsOneWidget);
      expect(find.text('DOCUVERSE 2.0'), findsOneWidget);
      expect(find.text('Upload document for OCR processing'), findsOneWidget);
    });

    testWidgets(
        'Dropzone renders without overflow at narrow 800x600 viewport '
        '(regression for Phase A follow-up #1 — AuthRequiredBanner mounted '
        'in AppShell reduces available vertical space)',
        (WidgetTester tester) async {
      // Phase A follow-up #1: AuthRequiredBanner mounted above TabRibbon
      // reduces the workstation's available vertical space. The dropzone
      // must wrap in SingleChildScrollView so it scrolls rather than
      // overflows at small viewports.
      tester.view.physicalSize = const Size(800, 600);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      // No exception = no RenderFlex overflow. The dropzone content is
      // visible (it scrolls into view inside SingleChildScrollView).
      expect(tester.takeException(), isNull);
      expect(find.byType(Scrollable), findsWidgets,
          reason: 'dropzone must scroll when viewport is tight');
      expect(find.text('Upload document for OCR processing'), findsOneWidget);
    });

    testWidgets('Renders full split-pane viewport when document is loaded',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      // Load sample doc
      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);

      await tester.pumpAndSettle();

      expect(find.text('Clear Document'), findsOneWidget);
      expect(find.text('Process Document'), findsOneWidget);
      expect(find.text('PAGES (3)'), findsOneWidget);
      // BottomProgressDock renders whenever a document is loaded.
      expect(find.byType(BottomProgressDock), findsOneWidget);
      expect(find.byType(RightControlDock), findsOneWidget);
      expect(find.byType(PageStrip), findsOneWidget);
    });

    testWidgets('Renders stacked layout when viewport is narrow',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(600, 1000);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      _loadDocumentWithBBox(container.read(workstationProvider.notifier));

      await tester.pumpAndSettle();

      // Stacked branch still surfaces the dock and page strip
      // in a scrollable column rather than a side-by-side Row.
      expect(find.byType(RightControlDock), findsOneWidget);
      expect(find.byType(PageStrip), findsOneWidget);
      expect(find.text('Process Document'), findsOneWidget);
    });

    testWidgets('Shows BBoxInspector once a bbox is selected',
        (WidgetTester tester) async {
      final ocrRepo = _MockOcrRepository();
      when(() => ocrRepo.renderDocumentPagePreview(
            fileBytes: any(named: 'fileBytes'),
            filename: any(named: 'filename'),
            pageIndex: any(named: 'pageIndex'),
          )).thenAnswer((_) async => null);
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest(
        ocrRepository: ocrRepo,
      ));
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);
      container.read(documentSelectionProvider.notifier).select(_invoiceBBox);

      await tester.pumpAndSettle();

      expect(find.byType(BBoxInspector), findsOneWidget);
      expect(find.text('Bounding Box Inspector'), findsOneWidget);
      expect(find.text('Invoice Title'), findsWidgets);
    });

    testWidgets(
        'Unified header bar renders multi-page navigation and switches pages via chevrons',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);

      await tester.pumpAndSettle();

      expect(find.text('Page 1 of 3'), findsWidgets);

      // Tap next page chevron
      final nextButton = find.byTooltip('Next page');
      expect(nextButton, findsOneWidget);
      await tester.tap(nextButton);
      await tester.pumpAndSettle();

      expect(container.read(workstationProvider).selectedPageIndex, equals(1));
      expect(find.text('Page 2 of 3'), findsWidgets);

      // Tap previous page chevron
      final prevButton = find.byTooltip('Previous page');
      expect(prevButton, findsOneWidget);
      await tester.tap(prevButton);
      await tester.pumpAndSettle();

      expect(container.read(workstationProvider).selectedPageIndex, equals(0));
      expect(find.text('Page 1 of 3'), findsWidgets);
    });

    testWidgets(
        'Unified header bar renders layer toggles and toggles showBBoxes and showHeatmap',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);

      await tester.pumpAndSettle();

      expect(find.text('Boxes'), findsOneWidget);
      expect(find.text('Heatmap'), findsOneWidget);

      // Default state: both showBBoxes and showHeatmap are true
      expect(container.read(workstationProvider).showBBoxes, isTrue);
      expect(container.read(workstationProvider).showHeatmap, isTrue);

      // Tap 'Boxes' toggle button
      await tester.tap(find.text('Boxes'));
      await tester.pumpAndSettle();
      expect(container.read(workstationProvider).showBBoxes, isFalse);

      // Tap 'Heatmap' toggle button
      await tester.tap(find.text('Heatmap'));
      await tester.pumpAndSettle();
      expect(container.read(workstationProvider).showHeatmap, isFalse);
    });

    testWidgets(
        'Wide layout mounts PageStrip with Axis.vertical on the left rail without layout exceptions',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);

      await tester.pumpAndSettle();

      expect(tester.takeException(), isNull);
      final pageStripFinder = find.byType(PageStrip);
      expect(pageStripFinder, findsOneWidget);
      final pageStrip = tester.widget<PageStrip>(pageStripFinder);
      expect(pageStrip.orientation, equals(Axis.vertical));

      // Tap on Page 2 thumbnail card (P.2)
      final p2Finder = find.text('P.2');
      expect(p2Finder, findsOneWidget);
      await tester.tap(p2Finder);
      await tester.pumpAndSettle();

      expect(container.read(workstationProvider).selectedPageIndex, equals(1));
      expect(tester.takeException(), isNull);
    });

    testWidgets(
        'Narrow layout mounts PageStrip with Axis.horizontal beneath viewport',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(600, 1000);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);

      await tester.pumpAndSettle();

      expect(tester.takeException(), isNull);
      final pageStripFinder = find.byType(PageStrip);
      expect(pageStripFinder, findsOneWidget);
      final pageStrip = tester.widget<PageStrip>(pageStripFinder);
      expect(pageStrip.orientation, equals(Axis.horizontal));
    });

    testWidgets(
        'BottomProgressDock repaints via select after a bbox is revised',
        (WidgetTester tester) async {
      // BottomProgressDock reads `workstationProvider` through
      // `.select((state) => state.documentRevisedCount)` rather than watching
      // the whole provider. This proves the narrowed subscription still
      // receives the new value after the state is memoized.
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      final notifier = container.read(workstationProvider.notifier);
      _loadDocumentWithBBox(notifier);
      await tester.pumpAndSettle();

      // Reads the value rendered next to the 'Repaired: ' metric pill.
      String repairedPillValue() {
        final labels = tester
            .widgetList<Text>(
              find.descendant(
                of: find.byType(BottomProgressDock),
                matching: find.byType(Text),
              ),
            )
            .map((t) => t.data)
            .toList();
        final idx = labels.indexOf('Repaired: ');
        expect(idx, isNonNegative, reason: 'Repaired metric pill must render');
        return labels[idx + 1]!;
      }

      expect(repairedPillValue(), '0');

      notifier.addOrUpdateBBox(0, _invoiceBBox.copyWith(revised: true));
      await tester.pumpAndSettle();

      expect(container.read(workstationProvider).documentRevisedCount, 1);
      expect(repairedPillValue(), '1');

      // A second revised block must keep the count truthful.
      notifier.addOrUpdateBBox(
        0,
        _invoiceBBox.copyWith(blockId: 'p0_b2', block: 2, revised: true),
      );
      await tester.pumpAndSettle();

      expect(container.read(workstationProvider).documentRevisedCount, 2);
      expect(repairedPillValue(), '2');
    });

    testWidgets(
        'Workstation displays activeModel in RightControlDock when document is loaded',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1920, 1080);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      await tester.pumpWidget(buildWorkstationTest());
      await tester.pumpAndSettle();

      final container = ProviderScope.containerOf(
          tester.element(find.byType(WorkstationScreen)));
      _loadDocumentWithBBox(container.read(workstationProvider.notifier));
      await tester.pumpAndSettle();

      // RightControlDock shows activeModel in the AI Engine card
      expect(find.text('datalab-to/chandra-ocr-2'), findsOneWidget);
    });
  });
}
