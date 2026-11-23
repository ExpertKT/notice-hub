"""规划工具的米制几何契约；固定坐标是测试样本，不是校园测绘。"""

import math
import unittest
from itertools import permutations

from noticehub.application import route_tools


# 合成样本的坐标故意挪到校园快照之外（x 加 20000）：挪进快照里就会被校园路网接上，
# 量出来的长度是绕楼的折线，这几条用例要验的是枚举/2-opt 的几何，不是校园测绘。
POIS = [
    {"id": "a", "name": "起点楼", "x": 20000, "y": 0},
    {"id": "b", "name": "远处楼", "x": 20600, "y": 0},
    {"id": "c", "name": "中间楼", "x": 20300, "y": 0},
]


class RouteToolsTest(unittest.TestCase):
    def test_route_shortens_walk(self):
        result = route_tools.plan_route(
            ["起点楼", "远处楼", "中间楼"], pois=POIS,
        )
        self.assertEqual(result["order"], ["起点楼", "中间楼", "远处楼"])
        self.assertEqual(result["distance_m"], 600)
        self.assertEqual(result["input_distance_m"], 900)
        self.assertEqual(result["saved_m"], 300)
        self.assertEqual(result["walk_minutes"], 8.57)
        self.assertEqual(
            [(leg["distance_m"], leg["walk_minutes"]) for leg in result["legs"]],
            [(300, 4.29), (300, 4.29)],
        )

    def test_explicit_start_and_exact_solution(self):
        pois = [dict(id=str(i), name=str(i), x=x, y=y) for i, (x, y) in enumerate(
            [(0, 0), (3, 4), (7, 1), (1, 9), (8, 8), (-3, 2), (5, -5), (-2, 7), (10, 0)]
        )]
        def length(order):
            return sum(math.hypot(pois[a]['x'] - pois[b]['x'], pois[a]['y'] - pois[b]['y'])
                       for a, b in zip((0,) + order, order))
        result = route_tools.plan_route([str(i) for i in range(1, 9)], start='0', pois=pois)
        self.assertEqual(result['distance_m'], round(min(map(length, permutations(range(1, 9)))), 1))
        self.assertEqual(result['order'][0], '0')
        self.assertEqual(result['algorithm'], 'exact')

    def test_large_route_uses_two_opt_and_never_worsens_input(self):
        # 同样挪到校园快照外：这 10 个点只做 2-opt 的几何样本。
        pois = [dict(id=str(i), name=str(i), x=20000 + x, y=y) for i, (x, y) in enumerate(
            [(73, 88), (67, 94), (61, 32), (95, 42), (89, 84), (95, 6), (69, 52), (83, 54), (97, 76), (3, 78)]
        )]
        result = route_tools.plan_route([str(i) for i in range(1, 10)], start='0', pois=pois)
        self.assertEqual(result['algorithm'], 'nearest_neighbor_2opt')
        self.assertEqual(set(result['order']), {str(i) for i in range(10)})
        self.assertLessEqual(result['distance_m'], result['input_distance_m'])
        self.assertLess(result['distance_m'], 293.9)  # 此样本的最近邻原路线 293.989 米，必须真的改进。
        order = [int(i) for i in result['order']]
        def length(indices):
            return sum(math.hypot(pois[a]['x'] - pois[b]['x'], pois[a]['y'] - pois[b]['y'])
                       for a, b in zip(indices, indices[1:]))
        for left in range(1, len(order) - 1):
            for right in range(left + 1, len(order)):
                candidate = order[:left] + order[left:right + 1][::-1] + order[right + 1:]
                self.assertGreaterEqual(length(candidate) + 1e-9, length(order))

    def test_radius_boundary_and_only_unfinished_tasks(self):
        pois = POIS + [dict(id='d', name='界外楼', x=300.01, y=0)]
        tasks = [dict(id=1, summary='中间楼交表', status='open'),
                 dict(id=2, summary='中间楼取书', status='done'),
                 dict(id=3, summary='界外楼领卡', status='open')]
        result = route_tools.poi_near('起点楼', 300, pois=pois, tasks=tasks)
        self.assertEqual([p['name'] for p in result['places']], ['起点楼', '中间楼'])
        self.assertEqual(result['tasks'], [dict(task_id=1, summary='中间楼交表', place='中间楼', distance_m=300)])
        self.assertEqual(route_tools.poi_near('起点楼', 0, pois=pois)['places'][0]['distance_m'], 0)

    def test_empty_unknown_and_invalid_arguments_fail(self):
        for points in ([], None, '起点楼', [None], ['不存在'], ['起点楼'] * 65):
            with self.subTest(points=points), self.assertRaises(ValueError):
                route_tools.plan_route(points, pois=POIS)
        with self.assertRaisesRegex(ValueError, '找不到'):
            route_tools.plan_route(['起点楼'], start='不存在', pois=POIS)
        for radius in (-1, float('nan'), float('inf'), None, True, 'bad'):
            with self.subTest(radius=radius), self.assertRaises(ValueError):
                route_tools.poi_near('起点楼', radius, pois=POIS)
        with self.assertRaisesRegex(ValueError, '找不到'):
            route_tools.poi_near('不存在', 300, pois=POIS)
        with self.assertRaisesRegex(ValueError, '坐标'):
            route_tools.plan_route(['坏楼'], pois=[dict(id='bad', name='坏楼', x=float('nan'), y=0)])

    def test_id_alias_duplicate_and_default_catalog(self):
        pois = [dict(POIS[0], aliases=['起点']), *POIS[1:]]
        result = route_tools.plan_route(['a', '起点', '远处楼'], pois=pois)
        self.assertEqual(result['order'], ['起点楼', '远处楼'])
        self.assertEqual(route_tools.plan_route(['图书馆'])['distance_m'], 0)
        self.assertEqual(route_tools.poi_near('图书馆', 0)['places'][0]['name'], '图书馆')
        with self.assertRaisesRegex(ValueError, '不唯一'):
            route_tools.plan_route(['起点楼'], pois=[*pois, dict(id='other', name='起点楼', x=2, y=2)])

    def test_contest_coordinates_are_computed_not_scripted(self):
        # 形态稿上那两个数：用内置楼的坐标现算，不是抄进代码里的。
        # 坐标随 campus-geo.json（OSM 楼面质心，0.9 米/像素）：直线 295.5 米；
        # 接上校园路网后这一段在地图上要绕楼走，折线 534.0 米（1.81 倍直线），
        # 报出来的就是这个走在路网上的长度，和地图画的是同一条线。
        result = route_tools.plan_route(['立德楼', '图书馆'])
        self.assertEqual(result['order'], ['立德楼', '图书馆'])
        self.assertEqual(result['distance_m'], 534.0)
        self.assertEqual(result['walk_minutes'], 7.63)
        self.assertEqual(result['legs'][0]['distance_m'], 534.0)
        self.assertEqual(result['legs'][0]['walk_minutes'], 7.63)

    def test_one_walk_speed_for_the_whole_app(self):
        """同一段路，路线工具和行程面板只能报一个时间。

        两处各写一个数（75 与 70 米/分钟）时，立德楼到图书馆 534.0 米在路线里是
        3.94 分钟、在行程面板里是 4.22 分钟——评委在同一个屏幕上对一眼就露了。
        这条按同一个距离复算两边，锁住「只有一个来源」。
        """
        from noticehub.application import trips

        self.assertEqual(route_tools.WALK_M_PER_MIN, trips.WALK_M_PER_MIN)
        result = route_tools.plan_route(['立德楼', '图书馆'])
        self.assertEqual(result['walk_minutes'],
                         round(result['distance_m'] / trips.WALK_M_PER_MIN, 2))
        self.assertIn('步速 %d 米/分钟' % trips.WALK_M_PER_MIN, result['basis'])
        self.assertNotIn('75 米/分钟', result['basis'])

    def test_each_leg_says_whether_it_had_to_be_drawn_as_a_straight_line(self):
        """界面要按这段腿标「按直线示意」；后端不标，那句话就没数据可依。"""
        routed = route_tools.plan_route(['博雅居', '立功楼'])
        self.assertFalse(routed['legs'][0]['degraded'])
        self.assertEqual(routed['legs'][0]['reason'], 'routed')

        # 原来这里拿「立德楼→立行楼」当走不通的例子，那是坐标换算错位算出来的：
        # 修好之后这一段能绕过去（2.05 倍直线，合法且不穿楼）。换成真的凑不出折线的一对。
        # 后来又换过一次：「图书馆→第二餐厅」在「吸附到最近一段路边」之后也能沿路网走了
        # （1.39 倍直线、不穿别人的楼），那就不是失败路径了。8号楼→第一餐厅仍旧凑不出折线。
        blocked = route_tools.plan_route(['8号楼', '第一餐厅'])
        self.assertTrue(blocked['legs'][0]['degraded'])
        self.assertEqual(blocked['legs'][0]['reason'], 'straight')

    def test_a_leg_that_rides_the_road_network_reports_the_polyline(self):
        """地图画的是折线，气泡报的必须是同一条线的长度，不能拿两端直线糊过去。

        立德楼→第一餐厅：直线 293.7 米，地图上要绕楼，折线约 379.5 米（1.29 倍）。
        这条路是格子避让建筑与水面走出来的（地图路层里这一段没有登记道路），
        所以文案只能说「可通行路径」，不许说「路网」——数据里根本没有那条路。
        """
        result = route_tools.plan_route(['立德楼', '第一餐厅'])
        leg = result['legs'][0]
        self.assertFalse(leg['degraded'])
        self.assertEqual(result['distance_m'], leg['distance_m'])
        self.assertEqual(result['walk_minutes'], round(result['distance_m'] / 70.0, 2))
        self.assertAlmostEqual(leg['distance_m'], 379.5, delta=379.5 * 0.05)
        self.assertIn('可通行路径', result['basis'])
        self.assertNotIn('路网', result['basis'])
        self.assertEqual(leg['via'], '沿可通行路径（避让建筑与水面）')

    def test_a_leg_that_could_not_be_routed_still_reports_the_straight_line(self):
        """接不上路网的那一段只能按直线估：数字还是直线，basis 也要说明，不许混成一种口径。"""
        from noticehub.application.campus import load_pois
        from noticehub.application.trips import _distance

        catalog = {p['name']: p for p in load_pois(None)}
        result = route_tools.plan_route(['8号楼', '第一餐厅'])
        leg = result['legs'][0]
        self.assertTrue(leg['degraded'])
        self.assertEqual(leg['distance_m'],
                         round(_distance(catalog['8号楼'], catalog['第一餐厅']), 1))
        self.assertEqual(result['distance_m'], leg['distance_m'])
        self.assertIn('直线', result['basis'])
